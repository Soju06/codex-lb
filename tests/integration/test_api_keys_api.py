from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi.responses import JSONResponse
from sqlalchemy import exc as sqlalchemy_exc
from sqlalchemy import select, text, update

import app.core.clients.proxy as core_proxy_module
import app.modules.api_keys.repository as api_keys_repository_module
import app.modules.proxy.api as proxy_api
import app.modules.proxy.load_balancer as load_balancer_module
import app.modules.proxy.service as proxy_module
from app.core.auth import generate_unique_account_id
from app.core.clients.proxy import ProxyResponseError
from app.core.openai.model_registry import ReasoningLevel, UpstreamModel, get_model_registry
from app.core.openai.models import OpenAIResponsePayload
from app.core.utils.time import utcnow
from app.db.models import (
    Account,
    AccountStatus,
    ApiKeyLimit,
    ApiKeyUsageReservation,
    LimitWindow,
    RequestLog,
    UsageHistory,
)
from app.db.session import SessionLocal
from app.modules.api_keys.last_used_coalescer import get_api_key_last_used_coalescer
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import (
    ApiKeyCreateData,
    ApiKeyInvalidError,
    ApiKeyRateLimitExceededError,
    ApiKeysService,
    LimitRuleInput,
)
from app.modules.model_sources.forwarding import (
    SourceChatCompletion,
    SourceResponsesStream,
    SourceTimings,
    SourceUsage,
    SourceUsageHolder,
)
from app.modules.request_logs.repository import RequestLogsRepository

pytestmark = pytest.mark.integration

_TEST_MODELS = ["model-alpha", "model-beta"]
_HIDDEN_MODEL = "model-hidden"


@pytest.mark.asyncio
async def test_astra_notes_preference_defaults_and_patch_semantics(async_client):
    created = await async_client.post("/api/api-keys/", json={"name": "notes preference"})
    assert created.status_code == 200
    key = created.json()
    assert key["autoEnableAstraNotes"] is False
    endpoint = f"/api/api-keys/{key['id']}"
    for payload, expected in [
        ({"autoEnableAstraNotes": True}, True),
        ({"name": "renamed"}, True),
        ({"autoEnableAstraNotes": None}, True),
        ({"autoEnableAstraNotes": False}, False),
    ]:
        response = await async_client.patch(endpoint, json=payload)
        assert response.status_code == 200
        assert response.json()["autoEnableAstraNotes"] is expected
        listed = await async_client.get("/api/api-keys/")
        stored = next(item for item in listed.json() if item["id"] == key["id"])
        assert stored["autoEnableAstraNotes"] is expected


def _make_upstream_model(slug: str, *, supported_in_api: bool = True) -> UpstreamModel:
    return UpstreamModel(
        slug=slug,
        display_name=slug,
        description=f"Test model {slug}",
        context_window=128000,
        input_modalities=("text",),
        supported_reasoning_levels=(ReasoningLevel(effort="medium", description="default"),),
        default_reasoning_level="medium",
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=supported_in_api,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"plus", "pro"}),
        raw={},
    )


async def _populate_test_registry() -> None:
    registry = get_model_registry()
    models = [_make_upstream_model(slug) for slug in _TEST_MODELS]
    await registry.update({"plus": models, "pro": models})


def _encode_jwt(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"header.{body}.sig"


def _make_auth_json(account_id: str, email: str) -> dict:
    payload = {
        "email": email,
        "chatgpt_account_id": account_id,
        "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"},
    }
    return {
        "tokens": {
            "idToken": _encode_jwt(payload),
            "accessToken": "access-token",
            "refreshToken": "refresh-token",
            "accountId": account_id,
        },
    }


async def _import_account(async_client, account_id: str, email: str) -> str:
    auth_json = _make_auth_json(account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200
    return generate_unique_account_id(account_id, email)


async def _create_model_source(
    async_client,
    *,
    name: str,
    model: str,
    supports_responses: bool = False,
    raw_metadata_json: str | None = None,
) -> str:
    model_entry = {
        "model": model,
        "displayName": model,
        "contextWindow": 8192,
        "maxOutputTokens": 1024,
        "supportsStreaming": True,
        "supportsTools": True,
    }
    if raw_metadata_json is not None:
        model_entry["rawMetadataJson"] = raw_metadata_json

    response = await async_client.post(
        "/api/model-sources/",
        json={
            "name": name,
            "baseUrl": f"https://{name}.example.invalid/v1",
            "apiKey": f"token-{name}",
            "supportsChatCompletions": True,
            "supportsResponses": supports_responses,
            "models": [model_entry],
        },
    )
    assert response.status_code == 200
    return response.json()["id"]


@pytest.mark.asyncio
async def test_api_key_collection_routes_accept_equivalent_slash_forms(async_client):
    canonical_list = await async_client.get("/api/api-keys/")
    unslashed_list = await async_client.get("/api/api-keys", follow_redirects=False)
    unslashed_create = await async_client.post(
        "/api/api-keys",
        json={"name": "unslashed-key", "allowedModels": []},
        follow_redirects=False,
    )

    assert {
        "canonical_get": canonical_list.status_code,
        "unslashed_get": unslashed_list.status_code,
        "unslashed_post": unslashed_create.status_code,
    } == {
        "canonical_get": 200,
        "unslashed_get": 200,
        "unslashed_post": 200,
    }
    assert unslashed_list.json() == canonical_list.json()
    assert unslashed_create.json()["key"].startswith("sk-clb-")


@pytest.mark.asyncio
async def test_api_keys_crud_and_regenerate(async_client):
    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "dev-key",
            "allowedModels": [],
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1000},
            ],
        },
    )
    assert create.status_code == 200
    payload = create.json()
    assert payload["name"] == "dev-key"
    assert re.fullmatch(r"sk-clb-[0-9a-f]{48}", payload["key"])
    assert payload["accountAssignmentScopeEnabled"] is False
    assert payload["assignedAccountIds"] == []
    assert len(payload["limits"]) == 1
    assert payload["limits"][0]["limitType"] == "total_tokens"
    assert payload["limits"][0]["maxValue"] == 1000
    assert "weeklyTokenLimit" not in payload
    key_id = payload["id"]
    first_key = payload["key"]

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    rows = listed.json()
    assert len(rows) == 1
    assert rows[0]["id"] == key_id
    assert "key" not in rows[0]
    assert rows[0]["accountAssignmentScopeEnabled"] is False
    assert rows[0]["assignedAccountIds"] == []
    assert len(rows[0]["limits"]) == 1

    updated = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={
            "name": "prod-key",
            "isActive": False,
        },
    )
    assert updated.status_code == 200
    updated_payload = updated.json()
    assert updated_payload["name"] == "prod-key"
    assert updated_payload["isActive"] is False

    regenerated = await async_client.post(f"/api/api-keys/{key_id}/regenerate")
    assert regenerated.status_code == 200
    regenerated_payload = regenerated.json()
    assert regenerated_payload["id"] == key_id
    assert re.fullmatch(r"sk-clb-[0-9a-f]{48}", regenerated_payload["key"])
    assert regenerated_payload["key"] != first_key

    deleted = await async_client.delete(f"/api/api-keys/{key_id}")
    assert deleted.status_code == 204

    listed_after_delete = await async_client.get("/api/api-keys/")
    assert listed_after_delete.status_code == 200
    assert listed_after_delete.json() == []


@pytest.mark.asyncio
async def test_api_key_create_with_transport_policy_override_round_trips(async_client):
    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "transport-policy-key",
            "transportPolicyOverride": "always_websocket",
        },
    )

    assert create.status_code == 200
    payload = create.json()
    assert payload["transportPolicyOverride"] == "always_websocket"

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    assert listed.json()[0]["transportPolicyOverride"] == "always_websocket"


@pytest.mark.asyncio
async def test_api_key_update_sets_and_clears_transport_policy_override(async_client):
    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "transport-policy-update-key",
        },
    )
    assert create.status_code == 200
    key_id = create.json()["id"]
    assert create.json()["transportPolicyOverride"] is None

    update = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={"transportPolicyOverride": "smart"},
    )
    assert update.status_code == 200
    assert update.json()["transportPolicyOverride"] == "smart"

    cleared = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={"transportPolicyOverride": None},
    )
    assert cleared.status_code == 200
    assert cleared.json()["transportPolicyOverride"] is None


@pytest.mark.asyncio
async def test_api_key_transport_policy_override_invalid_value_returns_400(async_client):
    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "transport-policy-invalid-key",
            "transportPolicyOverride": "sometimes",
        },
    )

    assert create.status_code == 400
    assert create.json()["error"]["code"] == "invalid_api_key_payload"


@pytest.mark.asyncio
async def test_create_api_key_preserves_empty_usage_sections(async_client):
    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "hidden-usage-key",
            "allowedModels": [],
            "usageSections": "",
        },
    )

    assert create.status_code == 200
    payload = create.json()
    assert payload["usageSections"] == ""

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    assert listed.json()[0]["usageSections"] == ""


@pytest.mark.asyncio
async def test_api_key_update_persists_assigned_account_ids(async_client):
    first_account_id = await _import_account(async_client, "acc-assigned-a", "assigned-a@example.com")
    second_account_id = await _import_account(async_client, "acc-assigned-b", "assigned-b@example.com")

    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "assigned-key",
        },
    )
    assert create.status_code == 200
    key_id = create.json()["id"]

    update = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={"assignedAccountIds": [first_account_id, second_account_id]},
    )
    assert update.status_code == 200
    assert update.json()["accountAssignmentScopeEnabled"] is True
    assert update.json()["assignedAccountIds"] == [first_account_id, second_account_id]

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    assert listed.json()[0]["accountAssignmentScopeEnabled"] is True
    assert listed.json()[0]["assignedAccountIds"] == [first_account_id, second_account_id]

    cleared = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={"assignedAccountIds": []},
    )
    assert cleared.status_code == 200
    assert cleared.json()["accountAssignmentScopeEnabled"] is False
    assert cleared.json()["assignedAccountIds"] == []


@pytest.mark.asyncio
async def test_api_key_create_persists_assigned_account_ids(async_client):
    first_account_id = await _import_account(async_client, "acc-create-a", "create-a@example.com")
    second_account_id = await _import_account(async_client, "acc-create-b", "create-b@example.com")

    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "assigned-create-key",
            "assignedAccountIds": [first_account_id, second_account_id],
        },
    )
    assert create.status_code == 200
    payload = create.json()
    assert payload["accountAssignmentScopeEnabled"] is True
    assert payload["assignedAccountIds"] == [first_account_id, second_account_id]

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    assert listed.json()[0]["accountAssignmentScopeEnabled"] is True
    assert listed.json()[0]["assignedAccountIds"] == [first_account_id, second_account_id]


@pytest.mark.asyncio
async def test_api_key_list_includes_pooled_credit_fields_for_selectable_assigned_accounts(async_client):
    active_account_id = await _import_account(async_client, "acc-pooled-active", "pooled-active@example.com")
    paused_account_id = await _import_account(async_client, "acc-pooled-paused", "pooled-paused@example.com")

    async with SessionLocal() as session:
        await session.execute(
            update(Account).where(Account.id == paused_account_id).values(status=AccountStatus.PAUSED)
        )
        session.add_all(
            [
                UsageHistory(account_id=active_account_id, window="primary", used_percent=25.0, window_minutes=300),
                UsageHistory(account_id=active_account_id, window="secondary", used_percent=10.0, window_minutes=10080),
                UsageHistory(account_id=paused_account_id, window="primary", used_percent=90.0, window_minutes=300),
                UsageHistory(account_id=paused_account_id, window="secondary", used_percent=90.0, window_minutes=10080),
            ]
        )
        await session.commit()

    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "pooled-response-key",
            "assignedAccountIds": [active_account_id, paused_account_id],
        },
    )
    assert create.status_code == 200

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    [row] = listed.json()
    assert row["pooledCapacityCreditsPrimary"] == 225.0
    assert row["pooledRemainingPercentPrimary"] == 75.0
    assert row["pooledRemainingPercentSecondary"] == 90.0


@pytest.mark.asyncio
async def test_deleted_assigned_accounts_do_not_fall_back_to_other_accounts(async_client, monkeypatch):
    await _populate_test_registry()
    monkeypatch.setattr(
        load_balancer_module,
        "_filter_accounts_for_model",
        lambda accounts, model, *, service_tier=None: accounts,
    )
    assigned_account_id = await _import_account(async_client, "acc-scoped", "scoped@example.com")
    await _import_account(async_client, "acc-fallback", "fallback@example.com")

    settings = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert settings.status_code == 200

    create = await async_client.post(
        "/api/api-keys/",
        json={"name": "deleted-scope-key"},
    )
    assert create.status_code == 200
    key_id = create.json()["id"]
    key = create.json()["key"]

    update = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={"assignedAccountIds": [assigned_account_id]},
    )
    assert update.status_code == 200

    delete = await async_client.delete(f"/api/accounts/{assigned_account_id}")
    assert delete.status_code == 200

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    listed_key = listed.json()[0]
    assert listed_key["assignedAccountIds"] == []
    assert listed_key["accountAssignmentScopeEnabled"] is True
    assert listed_key["pooledCapacityCreditsPrimary"] == 0.0
    assert listed_key["pooledRemainingPercentPrimary"] is None
    assert listed_key["pooledRemainingPercentSecondary"] is None

    usage = await async_client.get("/v1/usage", headers={"Authorization": f"Bearer {key}"})
    assert usage.status_code == 200
    assert usage.json()["account_pool_usage"] == {
        "primary": None,
        "secondary": None,
    }

    called = False

    async def fake_compact(payload, headers, access_token, account_id):
        del payload, headers, access_token, account_id
        nonlocal called
        called = True
        return OpenAIResponsePayload.model_validate({"output": []})

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": _TEST_MODELS[0], "instructions": "hi", "input": []},
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "no_accounts"
    assert called is False


@pytest.mark.asyncio
async def test_api_key_update_rejects_unknown_assigned_account_ids(async_client):
    create = await async_client.post(
        "/api/api-keys/",
        json={"name": "invalid-assignment-key"},
    )
    assert create.status_code == 200

    update = await async_client.patch(
        f"/api/api-keys/{create.json()['id']}",
        json={"assignedAccountIds": ["missing-account"]},
    )
    assert update.status_code == 400
    assert update.json()["error"]["code"] == "invalid_api_key_payload"


@pytest.mark.asyncio
async def test_api_key_create_rejects_unknown_assigned_account_ids(async_client):
    create = await async_client.post(
        "/api/api-keys/",
        json={"name": "invalid-create-assignment-key", "assignedAccountIds": ["missing-account"]},
    )
    assert create.status_code == 400
    assert create.json()["error"]["code"] == "invalid_api_key_payload"


@pytest.mark.asyncio
async def test_api_key_create_rejects_duplicate_limit_rules(async_client):
    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "duplicate-limits-key",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 100},
                {"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 200},
            ],
        },
    )

    assert create.status_code == 400
    assert create.json()["error"]["code"] == "invalid_api_key_payload"

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    assert listed.json() == []


@pytest.mark.asyncio
async def test_api_key_update_does_not_persist_assignments_when_limits_are_invalid(async_client):
    assigned_account_id = await _import_account(async_client, "acc-atomic", "atomic@example.com")

    create = await async_client.post(
        "/api/api-keys/",
        json={"name": "atomic-assignment-key"},
    )
    assert create.status_code == 200
    key_id = create.json()["id"]

    update = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={
            "assignedAccountIds": [assigned_account_id],
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 100},
                {"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 200},
            ],
        },
    )
    assert update.status_code == 400
    assert update.json()["error"]["code"] == "invalid_api_key_payload"

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    assert listed.json()[0]["assignedAccountIds"] == []


@pytest.mark.asyncio
async def test_api_key_update_rolls_back_base_fields_when_assignment_write_fails(async_client, monkeypatch):
    assigned_account_id = await _import_account(async_client, "acc-rollback", "rollback@example.com")

    create = await async_client.post(
        "/api/api-keys/",
        json={"name": "rollback-assignment-key"},
    )
    assert create.status_code == 200
    key_id = create.json()["id"]

    original_replace = ApiKeysRepository.replace_account_assignments

    async def fail_replace_account_assignments(self, key_id: str, account_ids: list[str], *, commit: bool = True):
        del account_ids, commit
        await original_replace(self, key_id, [], commit=False)
        raise RuntimeError("simulated assignment write failure")

    monkeypatch.setattr(ApiKeysRepository, "replace_account_assignments", fail_replace_account_assignments)

    with pytest.raises(RuntimeError, match="simulated assignment write failure"):
        await async_client.patch(
            f"/api/api-keys/{key_id}",
            json={
                "name": "should-not-persist",
                "assignedAccountIds": [assigned_account_id],
            },
        )

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    assert listed.json()[0]["name"] == "rollback-assignment-key"
    assert listed.json()[0]["assignedAccountIds"] == []


@pytest.mark.asyncio
async def test_api_keys_crud_with_legacy_weekly_limit(async_client):
    """Legacy weeklyTokenLimit field is auto-converted to a limit rule."""
    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "legacy-key",
            "weeklyTokenLimit": 500,
        },
    )
    assert create.status_code == 200
    payload = create.json()
    assert len(payload["limits"]) == 1
    assert payload["limits"][0]["limitType"] == "total_tokens"
    assert payload["limits"][0]["limitWindow"] == "weekly"
    assert payload["limits"][0]["maxValue"] == 500
    assert "weeklyTokenLimit" not in payload

    await async_client.delete(f"/api/api-keys/{payload['id']}")


@pytest.mark.asyncio
async def test_api_keys_update_limits(async_client):
    """Updating limits replaces the entire set."""
    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "update-limits-key",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1000},
            ],
        },
    )
    assert create.status_code == 200
    key_id = create.json()["id"]

    updated = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 500},
                {"limitType": "cost_usd", "limitWindow": "monthly", "maxValue": 10_000_000},
            ],
        },
    )
    assert updated.status_code == 200
    assert len(updated.json()["limits"]) == 2
    types = {li["limitType"] for li in updated.json()["limits"]}
    assert types == {"total_tokens", "cost_usd"}

    await async_client.delete(f"/api/api-keys/{key_id}")


@pytest.mark.asyncio
async def test_api_key_model_restriction_and_models_filter(async_client):
    await _populate_test_registry()
    model_ids = sorted(_TEST_MODELS)
    assert len(model_ids) >= 2
    allowed_model = model_ids[0]
    blocked_model = model_ids[1]

    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "restricted",
            "allowedModels": [allowed_model],
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]

    models = await async_client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert models.status_code == 200
    returned_ids = [item["id"] for item in models.json()["data"]]
    assert returned_ids == [allowed_model]

    blocked = await async_client.post(
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": blocked_model, "instructions": "hi", "input": [], "stream": True},
    )
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "model_not_allowed"


@pytest.mark.asyncio
async def test_api_key_rejects_enforced_model_outside_allowed_models(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "invalid-enforcement",
            "allowedModels": ["model-alpha"],
            "enforcedModel": "model-beta",
        },
    )
    assert created.status_code == 400
    assert created.json()["error"]["code"] == "invalid_api_key_payload"


@pytest.mark.asyncio
async def test_api_key_create_accepts_fast_service_tier_alias(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "fast-tier-key",
            "enforcedServiceTier": "fast",
        },
    )

    assert created.status_code == 200
    assert created.json()["enforcedServiceTier"] == "priority"


@pytest.mark.asyncio
async def test_api_key_update_accepts_fast_service_tier_alias(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "fast-tier-update-key",
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]

    updated = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={
            "enforcedServiceTier": "fast",
        },
    )

    assert updated.status_code == 200
    assert updated.json()["enforcedServiceTier"] == "priority"


@pytest.mark.asyncio
async def test_api_key_enforces_model_and_reasoning_for_responses(async_client, monkeypatch):
    await _populate_test_registry()
    model_ids = sorted(_TEST_MODELS)
    forced_model = model_ids[0]
    requested_model = model_ids[1]

    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "enforced-policy",
            "allowedModels": [forced_model],
            "enforcedModel": forced_model,
            "enforcedReasoningEffort": "high",
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]

    models = await async_client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert models.status_code == 200
    assert [item["id"] for item in models.json()["data"]] == [forced_model]

    await _import_account(async_client, "acc_enforced_key", "enforced-key@example.com")

    seen: dict[str, str | None] = {}

    async def fake_stream(payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        seen["model"] = payload.model
        seen["effort"] = payload.reasoning.effort if payload.reasoning else None
        usage = {"input_tokens": 3, "output_tokens": 2}
        event = {"type": "response.completed", "response": {"id": "resp_enforced", "usage": usage}}
        yield f"data: {json.dumps(event)}\n\n"

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": requested_model,
            "instructions": "hi",
            "input": [],
            "reasoning": {"effort": "low"},
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    assert seen["model"] == forced_model
    assert seen["effort"] == "high"

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).order_by(RequestLog.requested_at.desc()))
        latest_log = result.scalars().first()
        assert latest_log is not None
    assert latest_log.model == forced_model
    assert latest_log.reasoning_effort == "high"


@pytest.mark.asyncio
@pytest.mark.parametrize("later_effort", [None, "low"])
async def test_api_key_rejects_disallowed_configuration_update_effort(async_client, monkeypatch, later_effort):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={"name": "allowlist-update-effort", "allowedReasoningEfforts": ["low", "medium"]},
    )
    assert created.status_code == 200
    key = created.json()["key"]

    await _import_account(async_client, "acc_allowlist_update", "allowlist-update@example.com")

    upstream_calls: list[object] = []

    async def fake_stream(*args, **kwargs):
        upstream_calls.append(args)
        if False:
            yield ""

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    response = await async_client.post(
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "start"}]},
                {"type": "configuration_update", "reasoning": {"effort": "max"}},
                *([{"type": "configuration_update", "reasoning": {"effort": later_effort}}] if later_effort else []),
            ],
            "stream": False,
        },
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "reasoning_effort_not_allowed"
    assert upstream_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("later_effort", [None, "low"])
async def test_api_key_rejects_configuration_update_conflicting_with_enforced_effort(
    async_client, monkeypatch, later_effort
):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={"name": "enforced-conflict-update-effort", "enforcedReasoningEffort": "low"},
    )
    assert created.status_code == 200
    key = created.json()["key"]

    await _import_account(async_client, "acc_enforced_conflict", "enforced-conflict@example.com")

    upstream_calls: list[object] = []

    async def fake_stream(*args, **kwargs):
        upstream_calls.append(args)
        if False:
            yield ""

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    response = await async_client.post(
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "start"}]},
                {"type": "configuration_update", "reasoning": {"effort": "high"}},
                *([{"type": "configuration_update", "reasoning": {"effort": later_effort}}] if later_effort else []),
            ],
            "stream": False,
        },
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "reasoning_effort_not_allowed"
    assert upstream_calls == []


@pytest.mark.asyncio
async def test_api_key_allows_and_forwards_configuration_update_effort(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={"name": "allowlist-forward-update-effort", "allowedReasoningEfforts": ["low", "high"]},
    )
    assert created.status_code == 200
    key = created.json()["key"]

    await _import_account(async_client, "acc_allowlist_forward_update", "allowlist-forward-update@example.com")

    seen: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        seen["input"] = payload.input
        yield 'data: {"type":"response.completed","response":{"id":"resp_forward_update"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    request_input = [
        {"role": "user", "content": [{"type": "input_text", "text": "start"}]},
        {"type": "configuration_update", "reasoning": {"effort": "high"}},
    ]
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": request_input,
            "reasoning": {"effort": "low"},
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    assert seen["input"] == request_input

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).order_by(RequestLog.requested_at.desc()))
        latest_log = result.scalars().first()
    assert latest_log is not None
    assert latest_log.reasoning_effort == "high"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enforced_service_tier", "expected_service_tier"),
    [("fast", "priority"), ("ULTRAFAST", "ultrafast")],
)
async def test_api_key_enforces_service_tier_for_responses(
    async_client, monkeypatch, enforced_service_tier, expected_service_tier
):
    forced_model = "gpt-5.6-sol"

    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    account_id = await _import_account(
        async_client,
        f"acc_enforced_{expected_service_tier}_service_tier",
        f"enforced-{expected_service_tier}-service-tier@example.com",
    )
    advertising_model = replace(
        _make_upstream_model(forced_model),
        raw={"service_tiers": [{"slug": expected_service_tier}]},
    )
    await get_model_registry().update(
        {"pro": [advertising_model]},
        per_account_results={account_id: ("pro", [advertising_model])},
        active_account_plans={account_id: "pro"},
    )

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "enforced-service-tier",
            "allowedModels": [forced_model],
            "enforcedModel": forced_model,
            "enforcedServiceTier": enforced_service_tier,
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]
    assert created.json()["enforcedServiceTier"] == expected_service_tier

    seen: dict[str, str | None] = {}

    async def fake_stream(payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        seen["service_tier"] = payload.service_tier
        usage = {"input_tokens": 3, "output_tokens": 2}
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp_enforced_service_tier",
                "service_tier": expected_service_tier,
                "usage": usage,
            },
        }
        yield f"data: {json.dumps(event)}\n\n"

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": forced_model,
            "instructions": "hi",
            "input": [],
            "service_tier": "default",
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    assert seen["service_tier"] == expected_service_tier

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).order_by(RequestLog.requested_at.desc()))
        latest_log = result.scalars().first()
        assert latest_log is not None
        assert latest_log.requested_service_tier == expected_service_tier
        assert latest_log.actual_service_tier == expected_service_tier
        assert latest_log.service_tier == expected_service_tier


@pytest.mark.asyncio
@pytest.mark.parametrize("requested_service_tier", [None, "auto", "default"])
async def test_enforced_unadvertised_tier_uses_effective_tier_for_accounting_and_forwarding(
    async_client,
    monkeypatch,
    requested_service_tier,
):
    await _populate_test_registry()
    model = _TEST_MODELS[0]

    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "fallback-service-tier",
            "allowedModels": [model],
            "enforcedServiceTier": "priority",
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]
    await _import_account(async_client, "acc_fallback_service_tier", "fallback-service-tier@example.com")

    # Isolate the authoritative catalog answer that drives this regression.
    # Account selection still uses the populated registry above.
    monkeypatch.setattr(
        "app.modules.proxy.request_policy.get_model_registry",
        lambda: SimpleNamespace(model_advertises_service_tier=lambda _model, _tier: False),
    )
    seen: dict[str, object] = {}

    async def fake_enforce_limits(
        _api_key,
        *,
        request_model,
        request_service_tier,
        request_usage_budget=None,
    ):
        seen["accounting_model"] = request_model
        seen["accounting_service_tier"] = request_service_tier
        seen["request_usage_budget"] = request_usage_budget
        return None

    async def fake_stream(payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        seen["forwarded_payload"] = payload.to_payload()
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp_fallback_service_tier",
                "usage": {"input_tokens": 3, "output_tokens": 2},
            },
        }
        yield f"data: {json.dumps(event)}\n\n"

    monkeypatch.setattr(proxy_api, "_enforce_request_limits", fake_enforce_limits)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    request_payload = {"model": model, "instructions": "hi", "input": [], "stream": True}
    if requested_service_tier is not None:
        request_payload["service_tier"] = requested_service_tier

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json=request_payload,
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    assert seen["accounting_model"] == model
    assert seen["accounting_service_tier"] is None
    forwarded_payload = cast("dict[str, object]", seen["forwarded_payload"])
    assert "service_tier" not in forwarded_payload

    async with SessionLocal() as session:
        result = await session.execute(
            select(RequestLog).where(RequestLog.model == model).order_by(RequestLog.requested_at.desc())
        )
        latest_log = result.scalars().first()
        assert latest_log is not None
        assert latest_log.requested_service_tier is None


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/backend-api/codex/responses/compact", "/v1/responses/compact"])
async def test_api_key_enforces_model_and_reasoning_for_compact_responses(async_client, monkeypatch, endpoint):
    await _populate_test_registry()
    model_ids = sorted(_TEST_MODELS)
    forced_model = model_ids[0]
    requested_model = model_ids[1]

    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "enforced-compact-policy",
            "allowedModels": [forced_model],
            "enforcedModel": forced_model,
            "enforcedReasoningEffort": "high",
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]

    await _import_account(async_client, "acc_enforced_compact_key", "enforced-compact-key@example.com")

    seen: dict[str, str | None] = {}

    async def fake_compact(payload, _headers, _access_token, _account_id):
        seen["model"] = payload.model
        seen["effort"] = payload.reasoning.effort if payload.reasoning else None
        return OpenAIResponsePayload.model_validate(
            {
                "id": "resp_compact_enforced",
                "model": payload.model,
                "status": "completed",
                "usage": {
                    "input_tokens": 3,
                    "output_tokens": 2,
                    "reasoning_tokens": 4,
                    "total_tokens": 9,
                },
                "output": [],
            }
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    response = await async_client.post(
        endpoint,
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": requested_model,
            "instructions": "hi",
            "input": [],
            "reasoning": {"effort": "low"},
        },
    )
    assert response.status_code == 200
    assert response.json()["model"] == forced_model

    assert seen["model"] == forced_model
    assert seen["effort"] == "high"


@pytest.mark.asyncio
async def test_api_key_usage_tracking_and_request_log_link(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "usage-key",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1_000_000},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_usage_key", "usage-key@example.com")

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        usage = {"input_tokens": 10, "output_tokens": 5}
        event = {"type": "response.completed", "response": {"id": "resp_1", "usage": usage}}
        yield f"data: {json.dumps(event)}\n\n"

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": _TEST_MODELS[0],
            "instructions": "hi",
            "input": [],
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    # last_used_at is write-behind: the settlement records into the coalescer
    # and the periodic flusher persists it. Flush explicitly before asserting.
    flushed = await get_api_key_last_used_coalescer().flush()
    assert flushed == 1

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        row = await repo.get_by_id(key_id)
        assert row is not None
        assert row.last_used_at is not None

        # Verify usage tracked in limits table
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 15  # 10 input + 5 output

        result = await session.execute(select(RequestLog).order_by(RequestLog.requested_at.desc()))
        latest_log = result.scalars().first()
        assert latest_log is not None
        assert latest_log.api_key_id == key_id

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    listed_rows = listed.json()
    usage_key_row = next((row for row in listed_rows if row["id"] == key_id), None)
    assert usage_key_row is not None
    assert usage_key_row["usageSummary"] is not None
    assert usage_key_row["usageSummary"]["requestCount"] == 1
    assert usage_key_row["usageSummary"]["totalTokens"] == 15
    assert usage_key_row["usageSummary"]["cachedInputTokens"] == 0
    assert usage_key_row["usageSummary"]["totalCostUsd"] == 0.0


@pytest.mark.asyncio
async def test_source_routed_chat_completion_settles_api_key_usage(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    model = "vllm-chat-usage"
    source_id = await _create_model_source(async_client, name="vllm-usage", model=model)
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "source-usage-key",
            "assignedSourceIds": [source_id],
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1_000},
            ],
        },
    )
    assert created.status_code == 200
    assert created.json()["sourceAssignmentScopeEnabled"] is True
    key = created.json()["key"]
    key_id = created.json()["id"]
    observed: dict[str, object] = {}

    async def fake_forward(source, payload):
        observed["source_id"] = source.id
        observed["payload"] = dict(payload)
        return SourceChatCompletion(
            payload={
                "id": "chatcmpl_source_usage",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 11,
                    "completion_tokens": 7,
                    "total_tokens": 18,
                    "prompt_tokens_details": {"cached_tokens": 3},
                },
            },
            usage=SourceUsage(input_tokens=11, output_tokens=7, cached_input_tokens=3),
            timings=None,
            upstream_status_code=200,
        )

    monkeypatch.setattr(proxy_api, "forward_chat_completion", fake_forward)

    response = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 200
    assert response.json()["id"] == "chatcmpl_source_usage"
    assert observed["source_id"] == source_id
    forwarded_payload = cast("dict[str, object]", observed["payload"])
    assert forwarded_payload["model"] == model
    assert forwarded_payload["messages"] == [{"role": "user", "content": "hi"}]
    assert forwarded_payload["stream"] is False

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 18

        result = await session.execute(select(RequestLog).order_by(RequestLog.requested_at.desc()))
        latest_log = result.scalars().first()
        assert latest_log is not None
        assert latest_log.api_key_id == key_id
        assert latest_log.account_id is None
        assert latest_log.model_source_id == source_id
        assert latest_log.model_source_kind == "openai_compatible"
        assert latest_log.model == model
        assert latest_log.input_tokens == 11
        assert latest_log.output_tokens == 7
        assert latest_log.cached_input_tokens == 3
        assert latest_log.status == "success"


@pytest.mark.asyncio
async def test_source_routed_chat_completion_records_upstream_timings(async_client, monkeypatch):
    """vLLM (and compatible forks) can attach a ``metrics`` object with its own
    TTFT/generation timing alongside ``usage``; the request log must carry it
    through as latency_first_token_ms/latency_ms so the dashboard can apply its
    existing generation-only TPS calculation."""
    model = "vllm-chat-timings"
    source_id = await _create_model_source(async_client, name="vllm-timings", model=model)

    async def fake_forward(source, payload):
        return SourceChatCompletion(
            payload={
                "id": "chatcmpl_source_timings",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 28, "completion_tokens": 9, "total_tokens": 37},
                "metrics": {
                    "time_to_first_token_ms": 108.83,
                    "generation_time_ms": 162.98,
                    "queue_time_ms": 0.037,
                    "mean_itl_ms": 20.37,
                    "tokens_per_second": 33.11,
                },
            },
            usage=SourceUsage(input_tokens=28, output_tokens=9),
            timings=SourceTimings(latency_first_token_ms=109, latency_ms=272),
            upstream_status_code=200,
        )

    monkeypatch.setattr(proxy_api, "forward_chat_completion", fake_forward)

    response = await async_client.post(
        "/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 200

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).where(RequestLog.model_source_id == source_id))
        latest_log = result.scalars().first()
        assert latest_log is not None
        assert latest_log.latency_first_token_ms == 109
        assert latest_log.latency_ms == 272


@pytest.mark.asyncio
async def test_source_routed_chat_completion_applies_api_key_enforcement(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    model = "vllm-chat-enforced"
    source_id = await _create_model_source(
        async_client,
        name="vllm-enforced",
        model=model,
        raw_metadata_json='{"supports_reasoning": true}',
    )
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "source-enforced-key",
            "assignedSourceIds": [source_id],
            "enforcedReasoningEffort": "high",
            "enforcedServiceTier": "priority",
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]
    observed: dict[str, object] = {}

    async def fake_forward(source, payload):
        observed["payload"] = dict(payload)
        return SourceChatCompletion(
            payload={
                "id": "chatcmpl_source_enforced",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
            usage=SourceUsage(input_tokens=1, output_tokens=1, cached_input_tokens=0),
            timings=None,
            upstream_status_code=200,
        )

    monkeypatch.setattr(proxy_api, "forward_chat_completion", fake_forward)

    response = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": model,
            "messages": [{"role": "user", "content": "hi"}],
            "service_tier": "flex",
            "reasoning_effort": "low",
        },
    )

    assert response.status_code == 200
    forwarded_payload = cast("dict[str, object]", observed["payload"])
    assert forwarded_payload["reasoning_effort"] == "high"
    assert forwarded_payload["service_tier"] == "priority"

    # A source route is outside the subscription-account catalog boundary.
    # Even an authoritative "tier absent" answer for account models must not
    # strip the key's tier from the selected source request.
    monkeypatch.setattr(
        "app.modules.proxy.request_policy.get_model_registry",
        lambda: SimpleNamespace(model_advertises_service_tier=lambda _model, _tier: False),
    )
    response = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": model,
            "messages": [{"role": "user", "content": "hi again"}],
            "reasoning_effort": "low",
        },
    )
    assert response.status_code == 200
    source_fallback_control = cast("dict[str, object]", observed["payload"])
    assert source_fallback_control["service_tier"] == "priority"


@pytest.mark.asyncio
async def test_backend_codex_responses_routes_responses_capable_model_source(async_client, monkeypatch):
    model = "external-codex-responses"
    source_id = await _create_model_source(
        async_client,
        name="codex-responses-route",
        model=model,
        supports_responses=True,
    )
    observed: dict[str, object] = {}

    async def fake_stream(source, payload, **_kwargs):
        observed["source_id"] = source.id
        observed["payload"] = dict(payload)
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=2, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_source",'
                b'"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={"model": model, "instructions": "hi", "input": []},
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    assert observed["source_id"] == source_id
    forwarded_payload = cast("dict[str, object]", observed["payload"])
    assert forwarded_payload["model"] == model
    assert forwarded_payload["stream"] is True
    assert "tools" not in forwarded_payload
    assert any("resp_source" in line for line in lines)


@pytest.mark.asyncio
async def test_v1_responses_strips_replayed_tool_call_namespaces_for_model_source(async_client, monkeypatch):
    model = "external-v1-namespaced-replay"
    await _create_model_source(
        async_client,
        name="v1-namespaced-replay",
        model=model,
        supports_responses=True,
    )
    observed: dict[str, object] = {}

    async def fake_stream(source, payload, **_kwargs):
        observed["payload"] = dict(payload)
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=2, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_source_namespaced_replay",'
                b'"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": model,
            "input": [
                {
                    "type": "function_call",
                    "namespace": "collaboration",
                    "call_id": "call_1",
                    "name": "spawn_agent",
                    "arguments": "{}",
                },
                {
                    "type": "custom_tool_call",
                    "namespace": "exec",
                    "call_id": "call_2",
                    "name": "exec",
                    "input": "pwd",
                },
            ],
            "stream": True,
            "temperature": 0.2,
            "metadata": {"client": "source-compatible"},
        },
    )
    assert response.status_code == 200

    forwarded_payload = cast("dict[str, object]", observed["payload"])
    assert forwarded_payload["input"] == [
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "spawn_agent",
            "arguments": "{}",
        },
        {
            "type": "custom_tool_call",
            "call_id": "call_2",
            "name": "exec",
            "input": "pwd",
        },
    ]
    assert forwarded_payload["temperature"] == 0.2
    assert forwarded_payload["metadata"] == {"client": "source-compatible"}


@pytest.mark.asyncio
async def test_backend_codex_responses_filters_unsupported_model_source_tools(async_client, monkeypatch):
    model = "external-codex-responses-tools"
    await _create_model_source(
        async_client,
        name="codex-responses-tools",
        model=model,
        supports_responses=True,
        raw_metadata_json=(
            '{"source_request_overrides":{"options":{"num_ctx":32768},"model":"ignored-model","stream":false}}'
        ),
    )
    observed: dict[str, object] = {}

    async def fake_stream(source, payload, **_kwargs):
        observed["source_id"] = source.id
        observed["payload"] = dict(payload)
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=2, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_source_tools",'
                b'"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": model,
            "instructions": "hi",
            "input": [],
            "tools": [
                {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}},
                {"type": "namespace", "function": {"name": "multi_agent_v1"}},
                {"type": "web_search"},
            ],
            "tool_choice": "auto",
            "parallel_tool_calls": True,
        },
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    forwarded_payload = cast("dict[str, object]", observed["payload"])
    assert forwarded_payload["tools"] == [
        {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}}
    ]
    assert forwarded_payload["model"] == model
    assert forwarded_payload["options"] == {"num_ctx": 32768}
    # source_request_overrides must not clobber the proxy-owned stream flag.
    assert forwarded_payload["stream"] is True
    assert forwarded_payload["tool_choice"] == "auto"
    assert forwarded_payload["parallel_tool_calls"] is True
    assert any("resp_source_tools" in line for line in lines)


@pytest.mark.parametrize(
    "path",
    ["/backend-api/codex/responses", "/backend-api/codex/responses/", "/v1/responses", "/v1/responses/"],
)
@pytest.mark.asyncio
async def test_responses_preserves_collaboration_namespace_for_multi_agent_source(async_client, monkeypatch, path):
    """The collaboration namespace survives Responses forwarding for multi-agent sources."""
    model = "external-multi-agent-responses"

    await _create_model_source(
        async_client,
        name="multi-agent-responses",
        model=model,
        supports_responses=True,
        raw_metadata_json='{"tool_mode":"code_mode_only","multi_agent_version":"v2"}',
    )

    observed: dict[str, object] = {}

    async def fake_stream(source, payload, **_kwargs):
        observed["payload"] = dict(payload)

        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=2, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_multi_agent",'
                b'"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream)

    collaboration_tool = {
        "type": "namespace",
        "name": "collaboration",
        "description": "Tools for spawning and managing sub-agents.",
        "tools": [
            {
                "type": "function",
                "name": "spawn_agent",
                "parameters": {"type": "object", "properties": {"task": {"type": "string"}}},
            }
        ],
    }

    response = await async_client.post(
        path,
        json={
            "model": model,
            "instructions": "hi",
            "input": [],
            "stream": True,
            "tools": [collaboration_tool, {"type": "web_search"}],
            "tool_choice": {"type": "namespace", "name": "collaboration"},
            "parallel_tool_calls": True,
        },
    )

    assert response.status_code == 200

    forwarded_payload = cast("dict[str, object]", observed["payload"])

    assert forwarded_payload["tools"] == [collaboration_tool]

    assert forwarded_payload["tool_choice"] == {"type": "namespace", "name": "collaboration"}

    assert forwarded_payload["parallel_tool_calls"] is True


@pytest.mark.asyncio
async def test_backend_codex_responses_keeps_search_tools_for_capable_model_source(async_client, monkeypatch):
    model = "external-codex-responses-search"
    await _create_model_source(
        async_client,
        name="codex-responses-search",
        model=model,
        supports_responses=True,
        raw_metadata_json='{"supports_search_tool":true}',
    )
    observed: dict[str, object] = {}

    async def fake_stream(source, payload, **_kwargs):
        observed["payload"] = dict(payload)
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=2, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_source_search",'
                b'"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": model,
            "instructions": "hi",
            "input": [],
            "tools": [
                {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}},
                {"type": "web_search"},
                {"type": "namespace", "function": {"name": "multi_agent_v1"}},
            ],
            "tool_choice": {"type": "web_search"},
        },
    ) as response:
        assert response.status_code == 200
        [line async for line in response.aiter_lines() if line]

    forwarded_payload = cast("dict[str, object]", observed["payload"])
    assert forwarded_payload["tools"] == [
        {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}},
        {"type": "web_search"},
    ]
    # The forced choice references a tool that survived filtering; keep it.
    assert forwarded_payload["tool_choice"] == {"type": "web_search"}


@pytest.mark.asyncio
async def test_backend_codex_responses_keeps_legacy_alias_allowed_search_tool_choice(async_client, monkeypatch):
    model = "external-codex-responses-alias-allowed"
    await _create_model_source(
        async_client,
        name="codex-responses-alias-allowed",
        model=model,
        supports_responses=True,
        raw_metadata_json='{"supports_search_tool":true}',
    )
    observed: dict[str, object] = {}

    async def fake_stream(source, payload, **_kwargs):
        observed["payload"] = dict(payload)
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=2, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_source_alias_allowed",'
                b'"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": model,
            "instructions": "hi",
            "input": [],
            "tools": [
                {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}},
                {"type": "web_search_preview"},
                {"type": "namespace", "function": {"name": "multi_agent_v1"}},
            ],
            "tool_choice": {
                "type": "allowed_tools",
                "mode": "required",
                "tools": [
                    {"type": "function", "name": "run_shell"},
                    {"type": "web_search_preview"},
                ],
            },
        },
    ) as response:
        assert response.status_code == 200
        [line async for line in response.aiter_lines() if line]

    forwarded_payload = cast("dict[str, object]", observed["payload"])
    # The legacy alias in the tools list is normalized before filtering.
    assert forwarded_payload["tools"] == [
        {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}},
        {"type": "web_search"},
    ]
    # The allowed_tools entries get the same alias normalization, so the
    # forced search choice survives alongside the (normalized) search tool.
    assert forwarded_payload["tool_choice"] == {
        "type": "allowed_tools",
        "mode": "required",
        "tools": [
            {"type": "function", "name": "run_shell"},
            {"type": "web_search"},
        ],
    }


@pytest.mark.asyncio
async def test_backend_codex_responses_normalizes_allowed_tool_choice_alias_without_drops(async_client, monkeypatch):
    model = "external-codex-responses-alias-nodrop"
    await _create_model_source(
        async_client,
        name="codex-responses-alias-nodrop",
        model=model,
        supports_responses=True,
        raw_metadata_json='{"supports_search_tool":true}',
    )
    observed: dict[str, object] = {}

    async def fake_stream(source, payload, **_kwargs):
        observed["payload"] = dict(payload)
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=2, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_source_alias_nodrop",'
                b'"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": model,
            "instructions": "hi",
            "input": [],
            "tools": [
                {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}},
                {"type": "web_search_preview"},
            ],
            "tool_choice": {
                "type": "allowed_tools",
                "mode": "required",
                "tools": [{"type": "web_search_preview"}],
            },
        },
    ) as response:
        assert response.status_code == 200
        [line async for line in response.aiter_lines() if line]

    forwarded_payload = cast("dict[str, object]", observed["payload"])
    # Every tool is supported, so nothing is dropped and the tools list keeps
    # the normalized alias from request validation.
    assert forwarded_payload["tools"] == [
        {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}},
        {"type": "web_search"},
    ]
    # The nested allowed_tools alias must be normalized even when no tools were
    # dropped, so the forced choice matches the normalized tools list.
    assert forwarded_payload["tool_choice"] == {
        "type": "allowed_tools",
        "mode": "required",
        "tools": [{"type": "web_search"}],
    }


@pytest.mark.asyncio
async def test_backend_codex_responses_drops_tool_choice_referencing_dropped_source_tool(async_client, monkeypatch):
    model = "external-codex-responses-dangling-choice"
    await _create_model_source(
        async_client,
        name="codex-responses-dangling-choice",
        model=model,
        supports_responses=True,
    )
    observed: dict[str, object] = {}

    async def fake_stream(source, payload, **_kwargs):
        observed["payload"] = dict(payload)
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=2, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_source_dangling",'
                b'"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": model,
            "instructions": "hi",
            "input": [],
            "tools": [
                {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}},
                {"type": "web_search"},
            ],
            "tool_choice": {"type": "web_search"},
        },
    ) as response:
        assert response.status_code == 200
        [line async for line in response.aiter_lines() if line]

    forwarded_payload = cast("dict[str, object]", observed["payload"])
    assert forwarded_payload["tools"] == [
        {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}}
    ]
    # web_search was dropped, so a forced web_search choice must not be forwarded.
    assert "tool_choice" not in forwarded_payload


@pytest.mark.asyncio
async def test_backend_codex_responses_prunes_include_entries_of_dropped_source_tools(async_client, monkeypatch):
    model = "external-codex-responses-include-prune"
    await _create_model_source(
        async_client,
        name="codex-responses-include-prune",
        model=model,
        supports_responses=True,
    )
    observed: dict[str, object] = {}

    async def fake_stream(source, payload, **_kwargs):
        observed["payload"] = dict(payload)
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=2, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_source_include_prune",'
                b'"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": model,
            "instructions": "hi",
            "input": [],
            "tools": [
                {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}},
                {"type": "web_search"},
            ],
            "include": ["web_search_call.action.sources", "reasoning.encrypted_content"],
        },
    ) as response:
        assert response.status_code == 200
        [line async for line in response.aiter_lines() if line]

    forwarded_payload = cast("dict[str, object]", observed["payload"])
    assert forwarded_payload["tools"] == [
        {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}}
    ]
    # The web_search-specific include entry must be pruned with the dropped
    # tool; non-tool-specific entries stay untouched.
    assert forwarded_payload["include"] == ["reasoning.encrypted_content"]


@pytest.mark.asyncio
async def test_v1_responses_filters_unsupported_model_source_tools(async_client, monkeypatch):
    model = "external-v1-responses-tools"
    source_id = await _create_model_source(
        async_client,
        name="v1-responses-tools",
        model=model,
        supports_responses=True,
        raw_metadata_json=(
            '{"source_request_overrides":{"options":{"num_ctx":32768},"model":"ignored-model","stream":false}}'
        ),
    )
    observed: dict[str, object] = {}

    async def fake_stream(source, payload, **_kwargs):
        observed["source_id"] = source.id
        observed["payload"] = dict(payload)
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=2, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_v1_source_tools",'
                b'"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/v1/responses",
        json={
            "model": model,
            "input": "hi",
            "stream": True,
            "tools": [
                {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}},
                {"type": "web_search"},
            ],
            "tool_choice": {"type": "web_search"},
            "parallel_tool_calls": True,
        },
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    assert observed["source_id"] == source_id
    forwarded_payload = cast("dict[str, object]", observed["payload"])
    assert forwarded_payload["tools"] == [
        {"type": "function", "name": "run_shell", "parameters": {"type": "object", "properties": {}}}
    ]
    assert forwarded_payload["model"] == model
    assert forwarded_payload["options"] == {"num_ctx": 32768}
    assert forwarded_payload["stream"] is True
    assert "tool_choice" not in forwarded_payload
    assert any("resp_v1_source_tools" in line for line in lines)


@pytest.mark.asyncio
async def test_backend_codex_responses_compaction_trigger_refuses_model_source(async_client, monkeypatch):
    """A source-owned model has no remote compaction path: refuse before any dispatch."""
    model = "external-codex-responses-compact"
    await _create_model_source(
        async_client,
        name="codex-responses-compact",
        model=model,
        supports_responses=True,
    )

    async def fail_source(*args, **kwargs):
        del args, kwargs
        pytest.fail("compaction triggers must never reach a model source")

    async def fail_stream_responses(request, payload, context, api_key, **kwargs):
        del request, payload, context, api_key, kwargs
        pytest.fail("a source-owned compaction must not enter the subscription compact flow")

    monkeypatch.setattr(proxy_api, "stream_source_responses", fail_source)
    monkeypatch.setattr(proxy_api, "_stream_responses", fail_stream_responses)

    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": model,
            "instructions": "compact this turn",
            "input": [
                {"role": "user", "content": "hello"},
                {"type": "compaction_trigger"},
            ],
            "stream": True,
        },
    )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "compaction_unsupported"
    assert error["type"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_backend_codex_responses_file_pinned_payload_skips_model_source(async_client, monkeypatch):
    model = "external-codex-responses-file-pin"
    await _create_model_source(
        async_client,
        name="codex-responses-file-pin",
        model=model,
        supports_responses=True,
    )
    observed: dict[str, object] = {}

    async def fail_source(*args, **kwargs):
        del args, kwargs
        pytest.fail("file-pinned responses must use subscription routing")

    async def fake_stream_responses(request, payload, context, api_key, **kwargs):
        del request, context, api_key
        observed["model"] = payload.model
        observed["input"] = payload.input
        observed["codex_session_affinity"] = kwargs.get("codex_session_affinity")
        return JSONResponse({"ok": True})

    monkeypatch.setattr(proxy_api, "stream_source_responses", fail_source)
    monkeypatch.setattr(proxy_api, "_stream_responses", fake_stream_responses)

    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": model,
            "instructions": "read this file",
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_file", "file_id": "file_pinned"}],
                }
            ],
            "stream": True,
        },
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert observed == {
        "model": model,
        "input": [{"role": "user", "content": [{"type": "input_file", "file_id": "file_pinned"}]}],
        "codex_session_affinity": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("source_enabled", [True, False])
@pytest.mark.parametrize("compact", [False, True])
async def test_backend_codex_responses_recorded_previous_response_owner_skips_model_source(
    async_client, monkeypatch, source_enabled, compact
):
    model = "external-codex-responses-prev-id"
    previous_response_id = "resp_0ba42212936dca97016a0d52aec2588191bc2499d3088e4e3e"
    source_id = await _create_model_source(
        async_client,
        name="codex-responses-prev-id",
        model=model,
        supports_responses=True,
    )
    if not source_enabled:
        response = await async_client.patch(f"/api/model-sources/{source_id}", json={"isEnabled": False})
        assert response.status_code == 200
    account_id = await _import_account(async_client, "acct-prev-owner-codex", "prev-owner-codex@example.com")
    async with SessionLocal() as session:
        await RequestLogsRepository(session).add_log(
            account_id=account_id,
            request_id=previous_response_id,
            model=model,
            input_tokens=None,
            output_tokens=None,
            latency_ms=None,
            status="success",
            error_code=None,
        )
    observed: dict[str, object] = {}

    async def fail_source(*args, **kwargs):
        del args, kwargs
        pytest.fail("recorded subscription-owned previous_response_id must not use source routing")

    async def fake_stream_responses(request, payload, context, api_key, **kwargs):
        del request, context, api_key
        observed["model"] = payload.model
        observed["previous_response_id"] = payload.previous_response_id
        observed["codex_session_affinity"] = kwargs.get("codex_session_affinity")
        return JSONResponse({"ok": True})

    monkeypatch.setattr(proxy_api, "stream_source_responses", fail_source)
    monkeypatch.setattr(proxy_api, "_stream_responses", fake_stream_responses)

    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": model,
            "instructions": "continue",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "next"}]},
                *([{"type": "compaction_trigger"}] if compact else []),
            ],
            "previous_response_id": previous_response_id,
            "stream": True,
        },
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert observed == {
        "model": model,
        "previous_response_id": previous_response_id,
        "codex_session_affinity": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/backend-api/codex/responses", "/v1/responses"])
async def test_responses_recorded_turn_state_owner_skips_model_source(async_client, monkeypatch, route):
    model = f"external-responses-turn-state-owner-{route.rsplit('/', 1)[-1]}"
    turn_state = f"turn_responses_owner_{route.rsplit('/', 1)[-1]}"
    await _create_model_source(
        async_client,
        name=f"turn-state-owner-{route.rsplit('/', 1)[-1]}",
        model=model,
        supports_responses=True,
    )
    account_id = await _import_account(
        async_client,
        f"acct-turn-state-owner-{route.rsplit('/', 1)[-1]}",
        f"turn-state-owner-{route.rsplit('/', 1)[-1]}@example.com",
    )
    observed: dict[str, object] = {}
    owner_lookups: list[tuple[str, bool]] = []

    async def fail_source(*args, **kwargs):
        del args, kwargs
        pytest.fail("recorded subscription-owned turn state must not use source routing")

    async def fake_stream_responses(request, payload, context, api_key, **kwargs):
        del request, context, api_key, kwargs
        observed["model"] = payload.model
        observed["turn_state"] = payload.model_extra.get("x-codex-turn-state") if payload.model_extra else None
        return JSONResponse({"ok": True})

    async def fake_turn_state_owner(self, *, turn_state, api_key, fail_on_missing):
        del self
        assert api_key is None
        owner_lookups.append((turn_state, fail_on_missing))
        return account_id

    monkeypatch.setattr(proxy_api, "stream_source_responses", fail_source)
    monkeypatch.setattr(proxy_api, "_stream_responses", fake_stream_responses)
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_compact_turn_state_owner", fake_turn_state_owner)

    payload = {
        "model": model,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
        "stream": True,
    }
    if route.startswith("/backend-api"):
        payload["instructions"] = "continue"
    response = await async_client.post(route, headers={"x-codex-turn-state": turn_state}, json=payload)

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert owner_lookups == [(turn_state, False)]
    assert observed == {"model": model, "turn_state": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/backend-api/codex/responses", "/v1/responses"])
async def test_responses_recorded_owner_overrides_disabled_model_source(async_client, monkeypatch, route):
    model = f"external-disabled-source-owner-{route.rsplit('/', 1)[-1]}"
    previous_response_id = f"resp_disabled_source_owner_{route.rsplit('/', 1)[-1]}"
    source_id = await _create_model_source(
        async_client,
        name=f"disabled-{route.rsplit('/', 1)[-1]}",
        model=model,
        supports_responses=True,
    )
    disabled = await async_client.patch(f"/api/model-sources/{source_id}", json={"isEnabled": False})
    assert disabled.status_code == 200
    assert disabled.json()["isEnabled"] is False
    account_id = await _import_account(
        async_client,
        f"acct-disabled-owner-{route.rsplit('/', 1)[-1]}",
        f"disabled-owner-{route.rsplit('/', 1)[-1]}@example.com",
    )
    competing_account_id = await _import_account(
        async_client,
        f"acct-disabled-owner-competing-{route.rsplit('/', 1)[-1]}",
        f"disabled-owner-competing-{route.rsplit('/', 1)[-1]}@example.com",
    )
    assert competing_account_id != account_id
    async with SessionLocal() as session:
        await RequestLogsRepository(session).add_log(
            account_id=account_id,
            request_id=previous_response_id,
            model=model,
            input_tokens=None,
            output_tokens=None,
            latency_ms=None,
            status="success",
            error_code=None,
        )
    observed: dict[str, object] = {}

    async def fail_source(*args, **kwargs):
        del args, kwargs
        pytest.fail("a recorded subscription owner must bypass a disabled model source")

    async def fake_stream_responses(payload, _headers, _access_token, _account_id, **kwargs):
        observed["model"] = payload.model
        observed["previous_response_id"] = payload.previous_response_id
        observed["account_id"] = kwargs["codex_lb_account_id"]
        event = {
            "type": "response.completed",
            "response": {"id": "resp_owner", "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}},
        }
        yield f"data: {json.dumps(event)}\n\n"

    monkeypatch.setattr(proxy_api, "stream_source_responses", fail_source)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream_responses)

    payload = {
        "model": model,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
        "previous_response_id": previous_response_id,
        "stream": True,
    }
    if route.startswith("/backend-api"):
        payload["instructions"] = "continue"
    async with async_client.stream("POST", route, json=payload) as response:
        body = [line async for line in response.aiter_lines() if line]

    assert response.status_code == 200
    assert any("response.completed" in line for line in body)
    assert observed == {
        "model": model,
        "previous_response_id": previous_response_id,
        "account_id": account_id,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_response_mode", ["recorded_owner", "unrecorded_owner", "none"])
async def test_backend_codex_responses_disabled_source_compaction_continuity_scoped_key(
    async_client, monkeypatch, previous_response_mode
):
    from app.core.openai.model_registry import get_model_registry

    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    model = "gpt-5.6-sol"
    assert model in get_model_registry().get_models_with_fallback()
    source_id = await _create_model_source(
        async_client,
        name=f"codex-disabled-compact-{previous_response_mode}",
        model=model,
        supports_responses=True,
    )
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": f"disabled-source-compact-key-{previous_response_mode}",
            "assignedSourceIds": [source_id],
        },
    )
    assert created.status_code == 200
    assert created.json()["sourceAssignmentScopeEnabled"] is True
    key = created.json()["key"]
    key_id = created.json()["id"]

    patched = await async_client.patch(
        f"/api/model-sources/{source_id}",
        json={"isEnabled": False},
    )
    assert patched.status_code == 200
    assert patched.json()["isEnabled"] is False

    previous_response_id = "resp_0ba42212936dca97016a0d52aec2588191bc2499d3088e4e3f"
    if previous_response_mode == "recorded_owner":
        account_id = await _import_account(
            async_client,
            "acct-disabled-source-compact",
            "disabled-source-compact@example.com",
        )
        async with SessionLocal() as session:
            await RequestLogsRepository(session).add_log(
                account_id=account_id,
                api_key_id=key_id,
                request_id=previous_response_id,
                model=model,
                input_tokens=None,
                output_tokens=None,
                latency_ms=None,
                status="success",
                error_code=None,
            )

    observed: dict[str, object] = {}

    async def fail_source(*args, **kwargs):
        del args, kwargs
        pytest.fail("disabled source compaction must never dispatch to a model source")

    async def fake_stream_responses(request, payload, context, api_key, **kwargs):
        del request, context, api_key
        if previous_response_mode != "recorded_owner":
            pytest.fail("unanchored disabled-source compaction must not enter subscription flow")
        observed["model"] = payload.model
        observed["previous_response_id"] = payload.previous_response_id
        observed["codex_session_affinity"] = kwargs.get("codex_session_affinity")
        return JSONResponse({"ok": True})

    monkeypatch.setattr(proxy_api, "stream_source_responses", fail_source)
    monkeypatch.setattr(proxy_api, "_stream_responses", fake_stream_responses)

    body: dict[str, object] = {
        "model": model,
        "instructions": "continue",
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "next"}]},
            {"type": "compaction_trigger"},
        ],
        "stream": True,
    }
    if previous_response_mode != "none":
        body["previous_response_id"] = previous_response_id

    response = await async_client.post(
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json=body,
    )

    if previous_response_mode == "recorded_owner":
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        assert observed == {
            "model": model,
            "previous_response_id": previous_response_id,
            "codex_session_affinity": True,
        }
    else:
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "model_source_disabled"


@pytest.mark.asyncio
async def test_v1_responses_file_pinned_payload_skips_model_source(async_client, monkeypatch):
    model = "external-v1-responses-file-pin"
    await _create_model_source(
        async_client,
        name="v1-responses-file-pin",
        model=model,
        supports_responses=True,
    )
    observed: dict[str, object] = {}

    async def fail_source(*args, **kwargs):
        del args, kwargs
        pytest.fail("file-pinned /v1/responses must use subscription routing")

    async def fake_stream_responses(request, payload, context, api_key, **kwargs):
        del request, context, api_key, kwargs
        observed["model"] = payload.model
        return JSONResponse({"ok": True})

    monkeypatch.setattr(proxy_api, "stream_source_responses", fail_source)
    monkeypatch.setattr(proxy_api, "_stream_responses", fake_stream_responses)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": model,
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_file", "file_id": "file_pinned_v1"}],
                }
            ],
            "stream": True,
        },
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert observed["model"] == model


@pytest.mark.asyncio
@pytest.mark.parametrize("source_enabled", [True, False])
async def test_v1_responses_recorded_previous_response_owner_skips_model_source(
    async_client, monkeypatch, source_enabled
):
    model = "external-v1-responses-prev-id"
    previous_response_id = "resp_03ac4d75eac7c5d1016a0a619e8a688191b5267ba7ffac3111"
    source_id = await _create_model_source(
        async_client,
        name="v1-responses-prev-id",
        model=model,
        supports_responses=True,
    )
    if not source_enabled:
        response = await async_client.patch(f"/api/model-sources/{source_id}", json={"isEnabled": False})
        assert response.status_code == 200
    account_id = await _import_account(async_client, "acct-prev-owner-v1", "prev-owner-v1@example.com")
    async with SessionLocal() as session:
        await RequestLogsRepository(session).add_log(
            account_id=account_id,
            request_id=previous_response_id,
            model=model,
            input_tokens=None,
            output_tokens=None,
            latency_ms=None,
            status="success",
            error_code=None,
        )
    observed: dict[str, object] = {}

    async def fail_source(*args, **kwargs):
        del args, kwargs
        pytest.fail("recorded subscription-owned previous_response_id must not use /v1 source routing")

    async def fake_stream_responses(request, payload, context, api_key, **kwargs):
        del request, context, api_key, kwargs
        observed["model"] = payload.model
        observed["previous_response_id"] = payload.previous_response_id
        return JSONResponse({"ok": True})

    monkeypatch.setattr(proxy_api, "stream_source_responses", fail_source)
    monkeypatch.setattr(proxy_api, "_stream_responses", fake_stream_responses)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": model,
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
            "previous_response_id": previous_response_id,
            "stream": True,
        },
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert observed["model"] == model
    assert observed["previous_response_id"] == previous_response_id


@pytest.mark.asyncio
async def test_v1_responses_source_owned_previous_response_id_keeps_model_source(async_client, monkeypatch):
    model = "external-v1-responses-source-prev"
    previous_response_id = "resp_a3a82ffdf2f04456a7ca120deedc78dc47e172e56ed5338760"
    source_id = await _create_model_source(
        async_client,
        name="v1-responses-source-prev",
        model=model,
        supports_responses=True,
    )
    observed: dict[str, object] = {}

    async def fake_stream_source(source, payload, **_kwargs):
        observed["source_id"] = source.id
        observed["previous_response_id"] = payload.get("previous_response_id")
        observed["model"] = payload.get("model")
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=1, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_v1_source_prev",'
                b'"usage":{"input_tokens":1,"output_tokens":1}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    async def fail_subscription(*args, **kwargs):
        del args, kwargs
        pytest.fail("source-owned previous_response_id must keep model-source routing")

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream_source)
    monkeypatch.setattr(proxy_api, "_stream_responses", fail_subscription)

    async with async_client.stream(
        "POST",
        "/v1/responses",
        json={
            "model": model,
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
            "previous_response_id": previous_response_id,
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    assert observed["source_id"] == source_id
    assert observed["previous_response_id"] == previous_response_id
    assert observed["model"] == model
    assert any("resp_v1_source_prev" in line for line in lines)


@pytest.mark.asyncio
async def test_backend_codex_responses_source_owned_previous_response_id_keeps_model_source(async_client, monkeypatch):
    model = "external-codex-responses-source-prev"
    previous_response_id = "resp_b4b93aaef3f15567b8db231effed89ed58f283f67fe6449871"
    source_id = await _create_model_source(
        async_client,
        name="codex-responses-source-prev",
        model=model,
        supports_responses=True,
    )
    observed: dict[str, object] = {}

    async def fake_stream_source(source, payload, **_kwargs):
        observed["source_id"] = source.id
        observed["previous_response_id"] = payload.get("previous_response_id")
        observed["model"] = payload.get("model")
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=1, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_codex_source_prev",'
                b'"usage":{"input_tokens":1,"output_tokens":1}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    async def fail_subscription(*args, **kwargs):
        del args, kwargs
        pytest.fail("source-owned previous_response_id must keep model-source routing")

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream_source)
    monkeypatch.setattr(proxy_api, "_stream_responses", fail_subscription)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": model,
            "instructions": "continue",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "next"}]}],
            "previous_response_id": previous_response_id,
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    assert observed["source_id"] == source_id
    assert observed["previous_response_id"] == previous_response_id
    assert observed["model"] == model
    assert any("resp_codex_source_prev" in line for line in lines)


@pytest.mark.asyncio
async def test_v1_responses_compaction_trigger_keeps_model_source(async_client, monkeypatch):
    model = "external-v1-responses-compact"
    source_id = await _create_model_source(
        async_client,
        name="v1-responses-compact",
        model=model,
        supports_responses=True,
    )
    observed: dict[str, object] = {}

    async def fake_stream_source(source, payload, **_kwargs):
        observed["source_id"] = source.id
        observed["model"] = payload.get("model")
        observed["input"] = payload.get("input")
        usage_holder = SourceUsageHolder()

        async def body():
            usage_holder.usage = SourceUsage(input_tokens=1, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_v1_compact_source",'
                b'"usage":{"input_tokens":1,"output_tokens":1}}\n\n'
            )

        return SourceResponsesStream(body=body(), usage_holder=usage_holder, upstream_status_code=200)

    async def fail_subscription(*args, **kwargs):
        del args, kwargs
        pytest.fail("v1 compaction_trigger must remain eligible for model sources")

    monkeypatch.setattr(proxy_api, "stream_source_responses", fake_stream_source)
    monkeypatch.setattr(proxy_api, "_stream_responses", fail_subscription)

    async with async_client.stream(
        "POST",
        "/v1/responses",
        json={
            "model": model,
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
                {"type": "compaction_trigger"},
            ],
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    assert observed["source_id"] == source_id
    assert observed["model"] == model
    assert observed["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        {"type": "compaction_trigger"},
    ]
    assert any("resp_v1_compact_source" in line for line in lines)


@pytest.mark.asyncio
async def test_api_key_usage_summary_cost_respects_service_tier(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "priority-usage-summary",
            "limits": [
                {"limitType": "cost_usd", "limitWindow": "weekly", "maxValue": 100_000_000},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_priority_usage_summary", "priority-usage-summary@example.com")

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp_priority_usage_summary",
                "status": "completed",
                "service_tier": "priority",
                "usage": {
                    "input_tokens": 1_000_000,
                    "output_tokens": 1_000_000,
                    "total_tokens": 2_000_000,
                },
            },
        }
        yield f"data: {json.dumps(event)}\n\n"

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [],
            "stream": True,
            "service_tier": "priority",
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    listed_rows = listed.json()
    usage_key_row = next((row for row in listed_rows if row["id"] == key_id), None)
    assert usage_key_row is not None
    assert usage_key_row["usageSummary"] is not None
    assert usage_key_row["usageSummary"]["totalCostUsd"] == pytest.approx(35.0, abs=1e-6)


@pytest.mark.asyncio
async def test_api_key_usage_summary_uses_persisted_request_log_cost(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "persisted-usage-summary",
            "limits": [
                {"limitType": "cost_usd", "limitWindow": "weekly", "maxValue": 100_000_000},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_persisted_usage_summary", "persisted-usage-summary@example.com")

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp_persisted_usage_summary",
                "status": "completed",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "total_tokens": 15,
                },
            },
        }
        yield f"data: {json.dumps(event)}\n\n"

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": [],
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).where(RequestLog.api_key_id == key_id))
        log = result.scalar_one()
        await session.execute(update(RequestLog).where(RequestLog.id == log.id).values(cost_usd=7.654321))
        await session.commit()

    listed = await async_client.get("/api/api-keys/")
    assert listed.status_code == 200
    listed_rows = listed.json()
    usage_key_row = next((row for row in listed_rows if row["id"] == key_id), None)
    assert usage_key_row is not None
    assert usage_key_row["usageSummary"] is not None
    assert usage_key_row["usageSummary"]["totalCostUsd"] == pytest.approx(7.654321, abs=1e-6)


@pytest.mark.asyncio
async def test_api_key_create_accepts_uppercase_enforced_reasoning(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "uppercase-enforcement",
            "enforcedReasoningEffort": "HIGH",
        },
    )
    assert created.status_code == 200
    assert created.json()["enforcedReasoningEffort"] == "high"


@pytest.mark.asyncio
async def test_api_key_create_accepts_extended_enforced_reasoning(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "extended-enforcement",
            "enforcedReasoningEffort": "ULTRA",
        },
    )
    assert created.status_code == 200
    assert created.json()["enforcedReasoningEffort"] == "ultra"


@pytest.mark.asyncio
async def test_api_key_update_accepts_uppercase_enforced_reasoning(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "uppercase-enforcement-update",
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]

    updated = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={
            "enforcedReasoningEffort": "HIGH",
        },
    )
    assert updated.status_code == 200
    assert updated.json()["enforcedReasoningEffort"] == "high"


@pytest.mark.asyncio
async def test_api_key_update_accepts_extended_enforced_reasoning(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "extended-enforcement-update",
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]

    updated = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={
            "enforcedReasoningEffort": "MAX",
        },
    )
    assert updated.status_code == 200
    assert updated.json()["enforcedReasoningEffort"] == "max"


@pytest.mark.asyncio
async def test_api_key_reasoning_effort_allowlist_is_normalized_and_enforced(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "bounded-reasoning-key",
            "allowedReasoningEfforts": ["XHIGH", "low", "high", "low"],
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]
    key = created.json()["key"]
    assert created.json()["allowedReasoningEfforts"] == ["low", "high", "xhigh"]

    conflicting_update = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={"enforcedReasoningEffort": "low"},
    )
    assert conflicting_update.status_code == 400
    assert conflicting_update.json()["error"]["code"] == "invalid_api_key_payload"

    empty_create = await async_client.post(
        "/api/api-keys/",
        json={"name": "empty-reasoning-key", "allowedReasoningEfforts": []},
    )
    assert empty_create.status_code == 400

    enabled = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enabled.status_code == 200

    blocked = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "model-alpha",
            "instructions": "hello",
            "input": [],
            "reasoning": {"effort": "max"},
        },
    )
    assert blocked.status_code == 403
    assert blocked.json()["error"] == {
        "message": "This API key does not have access to reasoning effort 'max'",
        "type": "permission_error",
        "code": "reasoning_effort_not_allowed",
        "param": "reasoning.effort",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/backend-api/codex/responses/compact", "/v1/responses/compact"])
async def test_api_key_reasoning_allowlist_rejects_compact_before_upstream(async_client, monkeypatch, endpoint):
    enabled = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enabled.status_code == 200
    created = await async_client.post(
        "/api/api-keys/",
        json={"name": "compact-allowlist-key", "allowedReasoningEfforts": ["low"]},
    )
    assert created.status_code == 200
    key = created.json()["key"]

    async def fail_upstream(*_args, **_kwargs):
        raise AssertionError("compact upstream was reached after policy rejection")

    monkeypatch.setattr(proxy_module, "core_compact_responses", fail_upstream)
    response = await async_client.post(
        endpoint,
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "model-alpha", "instructions": "hi", "input": [], "reasoning": {"effort": "max"}},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "reasoning_effort_not_allowed"


@pytest.mark.asyncio
async def test_api_key_reasoning_allowlist_rejects_chat_completions_before_upstream(async_client, monkeypatch):
    enabled = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enabled.status_code == 200
    created = await async_client.post(
        "/api/api-keys/",
        json={"name": "chat-allowlist-key", "allowedReasoningEfforts": ["low"]},
    )
    assert created.status_code == 200
    key = created.json()["key"]

    async def fail_upstream(*_args, **_kwargs):
        raise AssertionError("chat completions upstream was reached after policy rejection")

    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_upstream)
    response = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "model-alpha",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "max",
        },
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "reasoning_effort_not_allowed"


@pytest.mark.asyncio
async def test_api_key_persistent_reasoning_allowlist_and_enforcement(async_client, monkeypatch):
    await _import_account(async_client, "acc_persistent_key", "persistent-key@example.com")

    enforced_resp = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "persistent-enforced",
            "enforcedReasoningEffort": "PERSISTENT",
        },
    )
    assert enforced_resp.status_code == 200
    assert enforced_resp.json()["enforcedReasoningEffort"] == "persistent"

    allowlist_resp = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "persistent-allowlist",
            "allowedReasoningEfforts": ["PERSISTENT", "low"],
        },
    )
    assert allowlist_resp.status_code == 200
    assert allowlist_resp.json()["allowedReasoningEfforts"] == ["low", "persistent"]
    allowlist_key = allowlist_resp.json()["key"]

    disallowed_resp = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "no-persistent-allowlist",
            "allowedReasoningEfforts": ["low", "medium"],
        },
    )
    assert disallowed_resp.status_code == 200
    disallowed_key = disallowed_resp.json()["key"]

    enabled = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enabled.status_code == 200

    seen_efforts: list[str | None] = []

    async def fake_stream(payload, *_args, **_kwargs):
        seen_efforts.append(payload.reasoning.effort if payload.reasoning else None)
        yield (
            'data: {"type": "response.completed", "response": '
            '{"id": "resp_persistent_ok", "usage": {"input_tokens": 1, "output_tokens": 1}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    for effort in ("persistent", "disabled"):
        allowed = await async_client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {allowlist_key}"},
            json={
                "model": "gpt-5.6-sol",
                "instructions": "hello",
                "input": [{"role": "user", "content": "hi"}],
                "reasoning": {"effort": effort},
                "stream": False,
            },
        )
        assert allowed.status_code == 200, allowed.text

    assert seen_efforts == ["disabled", "disabled"]

    for effort in ("persistent", "disabled", "none"):
        blocked = await async_client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {allowlist_key if effort == 'none' else disallowed_key}"},
            json={
                "model": "gpt-5.6-sol",
                "instructions": "hello",
                "input": [],
                "reasoning": {"effort": effort},
            },
        )
        assert blocked.status_code == 403
        assert blocked.json()["error"]["code"] == "reasoning_effort_not_allowed"


@pytest.mark.asyncio
async def test_stream_usage_logs_actual_service_tier(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "stream-actual-tier-key",
            "limits": [
                {"limitType": "cost_usd", "limitWindow": "weekly", "maxValue": 100_000_000},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_stream_actual_tier", "stream-actual-tier@example.com")

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp_stream_actual_tier",
                "status": "completed",
                "service_tier": "default",
                "usage": {
                    "input_tokens": 1_000_000,
                    "output_tokens": 1_000_000,
                    "total_tokens": 2_000_000,
                },
            },
        }
        yield f"data: {json.dumps(event)}\n\n"

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [],
            "stream": True,
            "service_tier": "priority",
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 27_500_000

        result = await session.execute(select(RequestLog).order_by(RequestLog.requested_at.desc()))
        latest_log = result.scalars().first()
        assert latest_log is not None
        assert latest_log.api_key_id == key_id
        assert latest_log.requested_service_tier == "priority"
        assert latest_log.actual_service_tier == "default"
        assert latest_log.service_tier == "default"


@pytest.mark.asyncio
async def test_stream_usage_logs_actual_service_tier_when_response_created_echoes_default(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "stream-created-tier-key",
            "limits": [
                {"limitType": "cost_usd", "limitWindow": "weekly", "maxValue": 100_000_000},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_stream_created_tier", "stream-created-tier@example.com")

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        created_event = {
            "type": "response.created",
            "response": {
                "id": "resp_stream_created_tier",
                "status": "in_progress",
                "service_tier": "default",
            },
        }
        completed_event = {
            "type": "response.completed",
            "response": {
                "id": "resp_stream_created_tier",
                "status": "completed",
                "usage": {
                    "input_tokens": 1_000_000,
                    "output_tokens": 1_000_000,
                    "total_tokens": 2_000_000,
                },
            },
        }
        yield f"data: {json.dumps(created_event)}\n\n"
        yield f"data: {json.dumps(completed_event)}\n\n"

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [],
            "stream": True,
            "service_tier": "priority",
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 27_500_000

        result = await session.execute(select(RequestLog).order_by(RequestLog.requested_at.desc()))
        latest_log = result.scalars().first()
        assert latest_log is not None
        assert latest_log.api_key_id == key_id
        assert latest_log.requested_service_tier == "priority"
        assert latest_log.actual_service_tier == "default"
        assert latest_log.service_tier == "default"


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/backend-api/codex/responses/compact", "/v1/responses/compact"])
@pytest.mark.parametrize("pooled", [False, True])
async def test_api_key_limit_applies_to_compact_responses(async_client, monkeypatch, endpoint, pooled):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "compact-usage-limit",
            "limits": [
                {
                    "limitType": "total_tokens",
                    "limitWindow": "5h",
                    "maxValue": 1000,
                    "poolShare": {"percent": 50, "capacityByPlan": {"plus": 20}},
                }
                if pooled
                else {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 10},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_compact_usage_key", "compact-usage-key@example.com")

    seen = {"calls": 0}

    async def fake_compact(_payload, _headers, _access_token, _account_id):
        seen["calls"] += 1
        return OpenAIResponsePayload.model_validate(
            {
                "id": "resp_compact_1",
                "model": _TEST_MODELS[0],
                "status": "completed",
                "usage": {
                    "input_tokens": 7,
                    "output_tokens": 5,
                    "total_tokens": 12,
                },
                "output": [],
            }
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    request_payload = {
        "model": _TEST_MODELS[0],
        "instructions": "hi",
        "input": [],
    }

    first = await async_client.post(
        endpoint,
        headers={"Authorization": f"Bearer {key}"},
        json=request_payload,
    )
    assert first.status_code == 200

    blocked = await async_client.post(
        endpoint,
        headers={"Authorization": f"Bearer {key}"},
        json=request_payload,
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limit_exceeded"
    assert seen["calls"] == 1

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 12  # 7 input + 5 output


@pytest.mark.asyncio
async def test_chat_completions_stream_finalizes_token_limit(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "chat-completions-token-limit",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 10},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_chat_token_limit", "chat-token-limit@example.com")

    seen = {"calls": 0}

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        seen["calls"] += 1
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_chat_token_limit","usage":'
            '{"input_tokens":7,"output_tokens":5,"total_tokens":12}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": _TEST_MODELS[0],
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    blocked = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": _TEST_MODELS[0],
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        },
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limit_exceeded"
    assert seen["calls"] == 1

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 12


@pytest.mark.asyncio
async def test_chat_completions_cursor_context_limit_releases_reservation(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "chat-completions-cursor-context-limit",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1000},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_chat_cursor_context_limit", "chat-cursor-context-limit@example.com")

    seen = {"calls": 0}

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        seen["calls"] += 1
        yield 'data: {"type":"response.created","response":{"id":"resp_cursor_context_limit"}}\n\n'
        yield 'data: {"type":"response.in_progress","response":{"id":"resp_cursor_context_limit"}}\n\n'
        yield (
            'data: {"type":"error","error":{"code":"context_length_exceeded",'
            '"message":"This model maximum context length was exceeded.",'
            '"type":"invalid_request_error"}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}", "User-Agent": "Cursor/1.0"},
        json={
            "model": _TEST_MODELS[0],
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    assert seen["calls"] == 1
    assert any('"total_tokens":1000000' in line for line in lines)

    async with SessionLocal() as session:
        reservations = (
            (await session.execute(select(ApiKeyUsageReservation).where(ApiKeyUsageReservation.api_key_id == key_id)))
            .scalars()
            .all()
        )
        assert [reservation.status for reservation in reservations] == ["released"]

        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 0


@pytest.mark.asyncio
async def test_chat_completions_stream_finalizes_cost_limit(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "chat-completions-cost-limit",
            "limits": [
                {"limitType": "cost_usd", "limitWindow": "weekly", "maxValue": 20_000_000},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_chat_cost_limit", "chat-cost-limit@example.com")

    seen = {"calls": 0}

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        seen["calls"] += 1
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_chat_cost_limit","model":"gpt-5.4",'
            '"service_tier":"default","usage":{"input_tokens":1000000,"output_tokens":1000000,'
            '"total_tokens":2000000}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "gpt-5.4",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    blocked = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "gpt-5.4",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        },
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limit_exceeded"
    assert seen["calls"] == 1

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 27_500_000


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/backend-api/codex/responses/compact", "/v1/responses/compact"])
@pytest.mark.parametrize("requested_service_tier", ["priority", "fast"])
async def test_compact_cost_limit_uses_canonical_request_service_tier_when_response_omits_echo(
    async_client,
    monkeypatch,
    endpoint,
    requested_service_tier,
):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "compact-priority-cost-limit",
            "limits": [
                {"limitType": "cost_usd", "limitWindow": "weekly", "maxValue": 30_000_000},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_compact_priority_cost", "compact-priority-cost@example.com")

    seen = {"calls": 0}

    async def fake_compact(_payload, _headers, _access_token, _account_id):
        seen["calls"] += 1
        return OpenAIResponsePayload.model_validate(
            {
                "id": "resp_compact_priority_cost",
                "model": "gpt-5.4",
                "status": "completed",
                "usage": {
                    "input_tokens": 1_000_000,
                    "output_tokens": 1_000_000,
                    "total_tokens": 2_000_000,
                },
                "output": [],
            }
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    request_payload = {
        "model": "gpt-5.4",
        "instructions": "hi",
        "input": [],
        "service_tier": requested_service_tier,
    }

    first = await async_client.post(
        endpoint,
        headers={"Authorization": f"Bearer {key}"},
        json=request_payload,
    )
    assert first.status_code == 200

    blocked = await async_client.post(
        endpoint,
        headers={"Authorization": f"Bearer {key}"},
        json=request_payload,
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limit_exceeded"
    assert seen["calls"] == 1

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 35_000_000


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/backend-api/codex/responses/compact", "/v1/responses/compact"])
async def test_compact_cost_limit_prefers_response_service_tier_over_request(
    async_client,
    monkeypatch,
    endpoint,
):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "compact-response-tier-cost-limit",
            "limits": [
                {"limitType": "cost_usd", "limitWindow": "weekly", "maxValue": 100_000_000},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_compact_response_tier", "compact-response-tier@example.com")

    async def fake_compact(_payload, _headers, _access_token, _account_id):
        return OpenAIResponsePayload.model_validate(
            {
                "id": "resp_compact_response_tier",
                "model": "gpt-5.4",
                "status": "completed",
                "service_tier": "default",
                "usage": {
                    "input_tokens": 1_000_000,
                    "output_tokens": 1_000_000,
                    "total_tokens": 2_000_000,
                },
                "output": [],
            }
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    response = await async_client.post(
        endpoint,
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [],
            "service_tier": "priority",
        },
    )
    assert response.status_code == 200

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 27_500_000


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
@pytest.mark.parametrize("actual_tier", ["ultrafast", "default"])
@pytest.mark.parametrize(
    "input_tokens,cached_tokens,output_tokens,ultrafast_costs,standard_costs",
    [
        pytest.param(100_000, 0, 10_000, (6.0, 0.0, 3.0), (1.0, 0.0, 0.5), id="uncached-output"),
        pytest.param(100_000, 100_000, 0, (0.0, 0.6, 0.0), (0.0, 0.1, 0.0), id="cached"),
        pytest.param(0, 0, 10_000, (0.0, 0.0, 3.0), (0.0, 0.0, 0.5), id="output"),
        pytest.param(272_000, 20_000, 10_000, (15.12, 0.12, 3.0), (2.52, 0.02, 0.5), id="short-boundary"),
        pytest.param(272_001, 20_000, 10_000, (30.24012, 0.24, 4.5), (5.04002, 0.04, 0.75), id="long-boundary"),
        pytest.param(32, 0, 7, (0.00192, 0.0, 0.0021), (0.00032, 0.0, 0.00035), id="microdollar-precision"),
        pytest.param(
            40, 3, 3, (0.00222, 0.000018, 0.0009), (0.00037, 0.000003, 0.00015), id="cached-microdollar-precision"
        ),
    ],
)
async def test_v1_responses_ultrafast_cost_logs_and_settlement(
    async_client,
    monkeypatch,
    stream,
    actual_tier,
    input_tokens,
    cached_tokens,
    output_tokens,
    ultrafast_costs,
    standard_costs,
):
    expected_costs = ultrafast_costs if actual_tier == "ultrafast" else standard_costs
    expected_total = sum(expected_costs)
    expected_microdollars = round(expected_total * 1_000_000)
    enabled = await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    assert enabled.status_code == 200
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "ultrafast-cost",
            "limits": [{"limitType": "cost_usd", "limitWindow": "weekly", "maxValue": expected_microdollars - 1}],
        },
    )
    assert created.status_code == 200
    key = created.json()
    await _import_account(async_client, "acc_ultrafast_cost", "ultrafast-cost@example.test")
    seen = {"calls": 0}
    recorded = asyncio.Event()
    settled = asyncio.Event()
    original_add_log = RequestLogsRepository.add_log
    original_finalize = ApiKeysService.finalize_usage_reservation

    async def observed_add_log(self, *args, **kwargs):
        result = await original_add_log(self, *args, **kwargs)
        recorded.set()
        return result

    async def observed_finalize(self, *args, **kwargs):
        result = await original_finalize(self, *args, **kwargs)
        settled.set()
        return result

    monkeypatch.setattr(RequestLogsRepository, "add_log", observed_add_log)
    monkeypatch.setattr(ApiKeysService, "finalize_usage_reservation", observed_finalize)

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        seen["calls"] += 1
        assert _payload.service_tier == "ultrafast"
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp_ultrafast_cost",
                "model": "gpt-6-astra",
                "status": "completed",
                "service_tier": actual_tier,
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                    "input_tokens_details": {"cached_tokens": cached_tokens},
                },
            },
        }
        yield f"data: {json.dumps(event)}\n\n"

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    headers = {"Authorization": f"Bearer {key['key']}"}
    body = {"model": "gpt-6-astra", "input": "hi", "stream": stream, "service_tier": "ultrafast"}
    response = await async_client.post("/v1/responses", headers=headers, json=body)
    assert response.status_code == 200
    await asyncio.wait_for(recorded.wait(), timeout=10)
    await asyncio.wait_for(settled.wait(), timeout=10)
    if stream:
        events = [
            json.loads(line.removeprefix("data: ")) for line in response.text.splitlines() if line.startswith("data: {")
        ]
        completed = next(event["response"] for event in events if event["type"] == "response.completed")
    else:
        completed = response.json()
    assert completed["service_tier"] == actual_tier
    async with SessionLocal() as session:
        log = (await session.scalars(select(RequestLog))).one()
        assert (log.requested_service_tier, log.actual_service_tier, log.service_tier) == (
            "ultrafast",
            actual_tier,
            actual_tier,
        )
        assert log.cost_usd == pytest.approx(expected_total)
        reservation = (await session.scalars(select(ApiKeyUsageReservation))).one()
        assert reservation.status == "finalized"
        assert reservation.cost_microdollars == expected_microdollars
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key["id"])
        assert limits[0].current_value == expected_microdollars
        await ApiKeysService(repo).finalize_usage_reservation(
            reservation.id,
            model="gpt-6-astra",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_tokens,
            service_tier=actual_tier,
        )
        limits = await repo.get_limits_by_key(key["id"])
        assert limits[0].current_value == expected_microdollars

    logs = await async_client.get("/api/request-logs?limit=1")
    assert logs.status_code == 200
    logged = logs.json()["requests"][0]
    assert logged["costUsd"] == pytest.approx(expected_total)
    for field, expected in zip(("inputUsd", "cachedInputUsd", "outputUsd"), expected_costs):
        assert logged["costBreakdown"][field] == pytest.approx(expected)
    assert logged["costBreakdown"]["totalUsd"] == pytest.approx(expected_total)
    blocked = await async_client.post("/v1/responses", headers=headers, json=body)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limit_exceeded"
    assert seen["calls"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("ultrafast", [False, True], ids=["standard", "ultrafast-rates"])
async def test_v1_responses_cache_writes_charge_logs_and_cost_limit(async_client, monkeypatch, stream, ultrafast):
    from app.core.usage import pricing

    expected_microdollars = 576 if ultrafast else 1_250_000
    expected_input_usd = 0.00027 if ultrafast else 1.25
    input_tokens = 5 if ultrafast else 100_000
    write_tokens = 2 if ultrafast else input_tokens
    read_tokens = 1 if ultrafast else 0
    output_tokens = 1 if ultrafast else 0
    if ultrafast:
        # Supply #2547's short-context rates and the 30-minute write rate at
        # the pricing boundary without activating a new tier in this PR.
        effective_rates = pricing._effective_rates

        def rates(usage, price, *, service_tier):
            if service_tier == "ultrafast":
                return 60.0, 6.0, 300.0, 75.0
            return effective_rates(usage, price, service_tier=service_tier)

        monkeypatch.setattr(pricing, "_effective_rates", rates)

    enabled = await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    assert enabled.status_code == 200
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "cache-write-cost",
            "limits": [{"limitType": "cost_usd", "limitWindow": "weekly", "maxValue": 1_100_000}],
        },
    )
    assert created.status_code == 200
    key = created.json()
    await _import_account(async_client, "acc_cache_write", "cache-write@example.com")

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp_cache_write_cost",
                "model": "gpt-6-astra",
                "status": "completed",
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "input_tokens_details": {"cached_tokens": read_tokens, "cache_write_tokens": write_tokens},
                },
            },
        }
        if ultrafast:
            event["response"]["service_tier"] = "ultrafast"
        yield f"data: {json.dumps(event)}\n\n"

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    headers = {"Authorization": f"Bearer {key['key']}"}
    body = {"model": "gpt-6-astra", "input": "hi", "stream": stream}
    response = await async_client.post("/v1/responses", headers=headers, json=body)
    assert response.status_code == 200

    async with SessionLocal() as session:
        log = (await session.scalars(select(RequestLog))).one()
        assert log.cost_usd == pytest.approx(expected_microdollars / 1_000_000)
        assert log.cache_write_input_tokens == write_tokens
        reservation = (await session.scalars(select(ApiKeyUsageReservation))).one()
        assert reservation.status == "finalized"
        assert reservation.cache_write_input_tokens == write_tokens
        assert reservation.cost_microdollars == expected_microdollars
        service = ApiKeysService(ApiKeysRepository(session))
        await service.finalize_usage_reservation(
            reservation.id,
            model="gpt-6-astra",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=read_tokens,
            service_tier="ultrafast" if ultrafast else None,
            cache_write_input_tokens=write_tokens,
        )
        limits = await ApiKeysRepository(session).get_limits_by_key(key["id"])
        assert limits[0].current_value == expected_microdollars

    logs = await async_client.get("/api/request-logs?limit=1")
    assert logs.status_code == 200
    assert logs.json()["requests"][0]["costUsd"] == pytest.approx(expected_microdollars / 1_000_000)
    assert logs.json()["requests"][0]["costBreakdown"]["inputUsd"] == pytest.approx(expected_input_usd)
    assert logs.json()["requests"][0]["costBreakdown"]["totalUsd"] == pytest.approx(expected_microdollars / 1_000_000)
    if not ultrafast:
        blocked = await async_client.post("/v1/responses", headers=headers, json=body)
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == "rate_limit_exceeded"


@pytest.mark.asyncio
async def test_v1_responses_non_stream_finalizes_cost_limit(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "v1-responses-cost-limit",
            "limits": [
                {"limitType": "cost_usd", "limitWindow": "weekly", "maxValue": 30_000_000},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_v1_responses_cost", "v1-responses-cost@example.com")

    seen = {"calls": 0}

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        seen["calls"] += 1
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_v1_cost_limit","model":"gpt-5.4",'
            '"status":"completed","service_tier":"default","usage":{"input_tokens":1000000,"output_tokens":1000000,'
            '"total_tokens":2000000}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    response = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "gpt-5.4", "input": "hi"},
    )
    assert response.status_code == 200

    second = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "gpt-5.4", "input": "hi"},
    )
    assert second.status_code == 200

    blocked = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "gpt-5.4", "input": "hi"},
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limit_exceeded"
    assert seen["calls"] == 2

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 55_000_000


@pytest.mark.asyncio
async def test_api_key_reservation_released_on_compact_upstream_failure(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "compact-upstream-fail",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 100},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_compact_upstream_fail", "compact-upstream-fail@example.com")

    async def failing_compact(_payload, _headers, _access_token, _account_id):
        raise ProxyResponseError(
            502,
            {"error": {"message": "upstream failed", "type": "server_error", "code": "upstream_error"}},
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", failing_compact)

    response = await async_client.post(
        "/v1/responses/compact",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": _TEST_MODELS[0], "instructions": "hi", "input": []},
    )
    assert response.status_code == 502

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 0


@pytest.mark.asyncio
async def test_api_key_reservation_released_when_compact_image_inlining_exceeds_wire_budget(
    async_client,
    monkeypatch,
):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "compact-inline-too-large",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 100},
            ],
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]
    key_id = created.json()["id"]
    await _import_account(async_client, "acc_compact_inline_too_large", "compact-inline-too-large@example.com")

    async def fake_inline(payload_dict, session, connect_timeout):
        del payload_dict, session, connect_timeout
        return {
            "model": _TEST_MODELS[0],
            "input": [{"role": "user", "content": "data:image/png;base64," + "A" * 500_000}],
            "parallel_tool_calls": False,
        }

    def unexpected_upstream_start(**kwargs):
        del kwargs
        pytest.fail("oversized transformed compact input must not reach upstream")

    monkeypatch.setattr(core_proxy_module, "_inline_input_image_urls", fake_inline)
    monkeypatch.setattr(core_proxy_module, "_maybe_log_upstream_request_start", unexpected_upstream_start)

    response = await async_client.post(
        "/v1/responses/compact",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": _TEST_MODELS[0],
            "instructions": "compact this image",
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": "https://example.com/image.png"}],
                }
            ],
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "responses_compact_input_too_large"
    assert response.json()["error"]["param"] == "input"
    async with SessionLocal() as session:
        limits = await ApiKeysRepository(session).get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 0


@pytest.mark.asyncio
async def test_api_key_limit_parallel_requests_do_not_exceed_quota(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "compact-parallel-limit",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 30},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_compact_parallel", "compact-parallel@example.com")

    async def fake_compact(_payload, _headers, _access_token, _account_id):
        await asyncio.sleep(0.05)
        return OpenAIResponsePayload.model_validate(
            {
                "id": "resp_compact_parallel",
                "model": _TEST_MODELS[0],
                "status": "completed",
                "usage": {
                    "input_tokens": 7,
                    "output_tokens": 3,
                    "total_tokens": 10,
                },
                "output": [],
            }
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    async def _send_once():
        return await async_client.post(
            "/v1/responses/compact",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": _TEST_MODELS[0], "instructions": "hi", "input": []},
        )

    responses = await asyncio.gather(*[_send_once() for _ in range(5)])
    allowed = [resp for resp in responses if resp.status_code == 200]
    blocked = [resp for resp in responses if resp.status_code == 429]
    assert len(allowed) >= 1
    assert len(allowed) + len(blocked) == 5

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value <= 30


@pytest.mark.asyncio
async def test_api_key_limit_atomic_with_global_and_model_scope(async_client):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "atomic-global-model",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 100},
                {
                    "limitType": "total_tokens",
                    "limitWindow": "weekly",
                    "maxValue": 5,
                    "modelFilter": _TEST_MODELS[0],
                },
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        model_limit = next(limit for limit in limits if limit.model_filter == _TEST_MODELS[0])
        model_limit.current_value = 5
        await session.commit()

    blocked = await async_client.post(
        "/v1/responses/compact",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": _TEST_MODELS[0], "instructions": "hi", "input": []},
    )
    assert blocked.status_code == 429

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        global_limit = next(limit for limit in limits if limit.model_filter is None)
        model_limit = next(limit for limit in limits if limit.model_filter == _TEST_MODELS[0])
        assert global_limit.current_value == 0
        assert model_limit.current_value == 5


@pytest.mark.asyncio
async def test_model_scoped_limit_allows_other_models(async_client, monkeypatch):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "model-scoped-limit",
            "limits": [
                {
                    "limitType": "total_tokens",
                    "limitWindow": "weekly",
                    "maxValue": 5,
                    "modelFilter": _TEST_MODELS[0],
                },
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_model_scoped_other", "model-scoped-other@example.com")

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        limits[0].current_value = 5
        await session.commit()

    async def fake_compact(_payload, _headers, _access_token, _account_id):
        return OpenAIResponsePayload.model_validate(
            {
                "id": "resp_model_scope_other",
                "model": _TEST_MODELS[1],
                "status": "completed",
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                "output": [],
            }
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    allowed = await async_client.post(
        "/v1/responses/compact",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": _TEST_MODELS[1], "instructions": "hi", "input": []},
    )
    assert allowed.status_code == 200


@pytest.mark.asyncio
async def test_model_scoped_limit_does_not_block_v1_models(async_client):
    await _populate_test_registry()

    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "model-scoped-v1-models",
            "limits": [
                {
                    "limitType": "total_tokens",
                    "limitWindow": "weekly",
                    "maxValue": 5,
                    "modelFilter": _TEST_MODELS[0],
                },
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        limits[0].current_value = 5
        await session.commit()

    allowed = await async_client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert allowed.status_code == 200


@pytest.mark.asyncio
async def test_global_limit_blocks_models_and_response_routes(async_client):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "global-limit-lock",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        limits[0].current_value = 1
        await session.commit()

    blocked_models = await async_client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert blocked_models.status_code == 429
    assert blocked_models.json()["error"]["code"] == "rate_limit_exceeded"

    blocked_responses = await async_client.post(
        "/v1/responses/compact",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": _TEST_MODELS[0], "instructions": "hi", "input": []},
    )
    assert blocked_responses.status_code == 429
    assert blocked_responses.json()["error"]["code"] == "rate_limit_exceeded"


@pytest.mark.asyncio
async def test_update_key_metadata_only_preserves_limit_usage_state(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "preserve-usage-metadata",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1000},
            ],
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]

    original_reset_at = utcnow() + timedelta(hours=12)
    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        limits[0].current_value = 345
        limits[0].reset_at = original_reset_at
        await session.commit()

    name_only = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={"name": "renamed-only"},
    )
    assert name_only.status_code == 200

    active_only = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={"isActive": False},
    )
    assert active_only.status_code == 200

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 345
        assert limits[0].reset_at == original_reset_at


@pytest.mark.asyncio
async def test_update_key_same_policy_and_max_change_preserve_usage_state(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "preserve-usage-policy",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1000},
            ],
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]

    original_reset_at = utcnow() + timedelta(hours=8)
    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        limits[0].current_value = 222
        limits[0].reset_at = original_reset_at
        await session.commit()

    unchanged = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1000},
            ],
        },
    )
    assert unchanged.status_code == 200

    max_changed = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 2000},
            ],
        },
    )
    assert max_changed.status_code == 200
    assert max_changed.json()["limits"][0]["maxValue"] == 2000

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 222
        assert limits[0].reset_at == original_reset_at
        assert limits[0].max_value == 2000


@pytest.mark.asyncio
async def test_update_limits_preserves_usage_committed_between_read_and_patch(
    async_client,
    monkeypatch: pytest.MonkeyPatch,
):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "preserve-interleaved-usage",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1000},
            ],
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]
    concurrent_value = 777
    concurrent_reset_at = utcnow() + timedelta(hours=6)

    original_get_limits = ApiKeysRepository.get_limits_by_key
    read_count = 0

    async def interleave_after_initial_read(self, key_id: str):
        nonlocal read_count
        limits = await original_get_limits(self, key_id)
        read_count += 1
        if read_count == 1:
            async with SessionLocal() as concurrent_session:
                await concurrent_session.execute(
                    update(ApiKeyLimit)
                    .where(ApiKeyLimit.api_key_id == key_id)
                    .values(current_value=concurrent_value, reset_at=concurrent_reset_at)
                )
                await concurrent_session.commit()
        return limits

    monkeypatch.setattr(ApiKeysRepository, "get_limits_by_key", interleave_after_initial_read)

    updated = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 2000},
            ],
        },
    )
    assert updated.status_code == 200

    async with SessionLocal() as session:
        limits = await ApiKeysRepository(session).get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == concurrent_value
        assert limits[0].reset_at == concurrent_reset_at
        assert limits[0].max_value == 2000


@pytest.mark.asyncio
async def test_update_key_reset_usage_requires_explicit_action(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "reset-usage-explicit",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1000},
            ],
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]

    original_reset_at = utcnow() + timedelta(hours=4)
    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        limits[0].current_value = 111
        limits[0].reset_at = original_reset_at
        await session.commit()

    untouched = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={"name": "still-no-reset"},
    )
    assert untouched.status_code == 200

    explicit_reset = await async_client.patch(
        f"/api/api-keys/{key_id}",
        json={"resetUsage": True},
    )
    assert explicit_reset.status_code == 200

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 0
        assert limits[0].reset_at > original_reset_at


@pytest.mark.asyncio
async def test_reset_expired_limits_background_fallback_advances_windows(async_client):
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "hourly-reset-fallback",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 1000},
                {"limitType": "cost_usd", "limitWindow": "weekly", "maxValue": 1000},
            ],
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]

    now = utcnow()
    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 2
        daily_limit = next(limit for limit in limits if limit.limit_window == LimitWindow.DAILY)
        weekly_limit = next(limit for limit in limits if limit.limit_window == LimitWindow.WEEKLY)
        daily_limit.current_value = 123
        daily_limit.reset_at = now - timedelta(days=2)
        weekly_limit.current_value = 456
        weekly_limit.reset_at = now - timedelta(days=14)
        await session.commit()

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        reset_count = await repo.reset_expired_limits(now=now)
        assert reset_count == 2

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        daily_limit = next(limit for limit in limits if limit.limit_window == LimitWindow.DAILY)
        weekly_limit = next(limit for limit in limits if limit.limit_window == LimitWindow.WEEKLY)
        assert daily_limit.current_value == 0
        assert daily_limit.reset_at == now + timedelta(days=1)
        assert weekly_limit.current_value == 0
        assert weekly_limit.reset_at == now + timedelta(days=7)


@pytest.mark.asyncio
async def test_reset_expired_limits_background_fallback_processes_batches(async_client, monkeypatch):
    monkeypatch.setattr(api_keys_repository_module, "_EXPIRED_LIMIT_RESET_BATCH_SIZE", 2)

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "batched-reset",
            "allowedModels": [],
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 1000},
                {"limitType": "input_tokens", "limitWindow": "weekly", "maxValue": 1000},
                {"limitType": "output_tokens", "limitWindow": "monthly", "maxValue": 1000},
            ],
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]

    now = utcnow()
    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 3
        for limit in limits:
            limit.current_value = 42
            if limit.limit_window == LimitWindow.DAILY:
                limit.reset_at = now - timedelta(days=2)
            elif limit.limit_window == LimitWindow.WEEKLY:
                limit.reset_at = now - timedelta(days=14)
            else:
                limit.reset_at = now - timedelta(days=60)
        await session.commit()

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        reset_count = await repo.reset_expired_limits(now=now)
        assert reset_count == 3

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        by_window = {limit.limit_window: limit for limit in limits}
        assert by_window[LimitWindow.DAILY].current_value == 0
        assert by_window[LimitWindow.DAILY].reset_at == now + timedelta(days=1)
        assert by_window[LimitWindow.WEEKLY].current_value == 0
        assert by_window[LimitWindow.WEEKLY].reset_at == now + timedelta(days=7)
        assert by_window[LimitWindow.MONTHLY].current_value == 0
        assert by_window[LimitWindow.MONTHLY].reset_at == now + timedelta(days=30)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_size", [1, 2])
async def test_reset_expired_limits_skips_legacy_sqlite_timestamps(async_client, monkeypatch, batch_size):
    monkeypatch.setattr(api_keys_repository_module, "_EXPIRED_LIMIT_RESET_BATCH_SIZE", batch_size)

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "legacy-timestamp-reset",
            "allowedModels": [],
            "limits": [
                {"limitType": limit_type, "limitWindow": "daily", "maxValue": 1000}
                for limit_type in ("total_tokens", "input_tokens", "output_tokens", "cost_usd", "credits")
            ],
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]
    now = datetime(2026, 10, 19)
    expired_at = datetime(2026, 9, 19, 10, 30, 18)
    future_reset_at = now + timedelta(days=1)

    async with SessionLocal() as session:
        if session.get_bind().dialect.name != "sqlite":
            pytest.skip("Second-precision DateTime text comparison is SQLite-specific")
        repo = ApiKeysRepository(session)
        limits = sorted(await repo.get_limits_by_key(key_id), key=lambda limit: limit.id)
        assert len(limits) == 5
        skipped_ids = [limit.id for limit in limits[:2]]
        resettable_ids = [limit.id for limit in limits[2:4]]
        future_id = limits[4].id
        for limit in limits:
            limit.current_value = 42
            limit.reset_at = future_reset_at if limit.id == future_id else expired_at
        await session.commit()
        # Bypass SQLAlchemy's datetime binder to reproduce legacy SQLite text.
        for limit_id in skipped_ids:
            await session.execute(
                text("UPDATE api_key_limits SET reset_at = :reset_at WHERE id = :id"),
                {"reset_at": "2026-09-19 10:30:18", "id": limit_id},
            )
        await session.commit()

    async with SessionLocal() as session:
        select_count = 0
        expected_selects = 4 // batch_size + 1
        execute = session.execute

        async def bounded_execute(statement, *args, **kwargs):
            nonlocal select_count
            if statement.is_select:
                select_count += 1
                assert select_count <= expected_selects, "Expired-limit sweep reselected guarded misses"
            return await execute(statement, *args, **kwargs)

        monkeypatch.setattr(session, "execute", bounded_execute)
        reset_count = await ApiKeysRepository(session).reset_expired_limits(now=now)
        assert reset_count == 2
        assert select_count == expected_selects

    async with SessionLocal() as session:
        limits = {limit.id: limit for limit in await ApiKeysRepository(session).get_limits_by_key(key_id)}
        for limit_id in skipped_ids:
            assert limits[limit_id].current_value == 42
            assert limits[limit_id].reset_at == expired_at
        for limit_id in resettable_ids:
            assert limits[limit_id].current_value == 0
            assert limits[limit_id].reset_at == datetime(2026, 10, 19, 10, 30, 18)
        assert limits[future_id].current_value == 42
        assert limits[future_id].reset_at == future_reset_at


@pytest.mark.asyncio
async def test_release_stale_usage_reservations_restores_reserved_usage(async_client, monkeypatch):
    del async_client
    now = utcnow()
    writer_section_entries = 0

    @contextlib.asynccontextmanager
    async def fake_sqlite_writer_section():
        nonlocal writer_section_entries
        writer_section_entries += 1
        yield

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        service = ApiKeysService(repo)
        created = await service.create_key(
            ApiKeyCreateData(
                name="stale-reservation-cleanup",
                allowed_models=None,
                expires_at=None,
                limits=[
                    LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=50_000),
                ],
            )
        )
        stale = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
        stale_second = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
        abandoned_before_first_heartbeat = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
        fresh = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
        assert stale is not None
        assert stale_second is not None
        assert abandoned_before_first_heartbeat is not None
        assert fresh is not None
        await session.execute(
            update(ApiKeyUsageReservation)
            .where(ApiKeyUsageReservation.id.in_([stale.reservation_id, stale_second.reservation_id]))
            .values(created_at=now - timedelta(hours=8), updated_at=now - timedelta(hours=7))
        )
        await session.execute(
            update(ApiKeyUsageReservation)
            .where(ApiKeyUsageReservation.id == abandoned_before_first_heartbeat.reservation_id)
            .values(created_at=now - timedelta(hours=7), updated_at=now - timedelta(hours=7))
        )
        await session.execute(
            update(ApiKeyUsageReservation)
            .where(ApiKeyUsageReservation.id == fresh.reservation_id)
            .values(created_at=now - timedelta(hours=7), updated_at=now)
        )
        await session.commit()

    async with SessionLocal() as session:
        monkeypatch.setattr(api_keys_repository_module, "sqlite_writer_section", fake_sqlite_writer_section)
        repo = ApiKeysRepository(session)
        released_count = await repo.release_stale_usage_reservations(cutoff=now - timedelta(hours=6), batch_size=1)
        assert released_count == 3
        assert len(session.identity_map) == 0

    assert writer_section_entries == 4

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        stale_reservation = await repo.get_usage_reservation(stale.reservation_id)
        stale_second_reservation = await repo.get_usage_reservation(stale_second.reservation_id)
        abandoned_reservation = await repo.get_usage_reservation(abandoned_before_first_heartbeat.reservation_id)
        fresh_reservation = await repo.get_usage_reservation(fresh.reservation_id)
        assert stale_reservation is not None
        assert stale_reservation.status == "released"
        assert stale_reservation.items[0].actual_delta == 0
        assert stale_second_reservation is not None
        assert stale_second_reservation.status == "released"
        assert stale_second_reservation.items[0].actual_delta == 0
        assert abandoned_reservation is not None
        assert abandoned_reservation.status == "released"
        assert abandoned_reservation.items[0].actual_delta == 0
        assert fresh_reservation is not None
        assert fresh_reservation.status == "reserved"

        limits = await repo.get_limits_by_key(created.id)
        assert len(limits) == 1
        assert limits[0].current_value == fresh_reservation.items[0].reserved_delta


@pytest.mark.asyncio
async def test_limit_free_admission_creates_no_reservation_rows(async_client):
    """Limit-free keys skip the reservation ledger: admission returns no
    reservation, writes no rows, and stale-reservation reclamation has
    nothing to release; limited keys keep creating reservations."""
    del async_client
    now = utcnow()

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        service = ApiKeysService(repo)
        unlimited = await service.create_key(
            ApiKeyCreateData(name="limit-free-admission", allowed_models=None, expires_at=None)
        )
        limited = await service.create_key(
            ApiKeyCreateData(
                name="limited-admission-regression",
                allowed_models=None,
                expires_at=None,
                limits=[
                    LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=50_000),
                ],
            )
        )
        unlimited_reservation = await service.enforce_limits_for_request(unlimited.id, request_model="gpt-5.1")
        limited_reservation = await service.enforce_limits_for_request(limited.id, request_model="gpt-5.1")

    assert unlimited_reservation is None
    assert limited_reservation is not None
    assert limited_reservation.has_applicable_limits is True

    async with SessionLocal() as session:
        rows = await session.execute(
            select(ApiKeyUsageReservation).where(ApiKeyUsageReservation.api_key_id == unlimited.id)
        )
        assert rows.scalars().all() == []
        repo = ApiKeysRepository(session)
        limited_row = await repo.get_usage_reservation(limited_reservation.reservation_id)
        assert limited_row is not None
        assert limited_row.status == "reserved"
        # A future cutoff would reclaim any reserved row; the limit-free key
        # contributed none, so only the limited key's reservation is released.
        released_count = await repo.release_stale_usage_reservations(
            cutoff=now + timedelta(hours=1),
            max_age_cutoff=now + timedelta(hours=1),
        )
        assert released_count == 1


@pytest.mark.asyncio
async def test_enforce_limits_lazy_reset_and_expiry_with_narrowed_admission_load(async_client):
    """Regression for the narrowed admission load (``get_for_limit_enforcement``).

    The enforcement path loads only ``is_active``/``expires_at`` plus the
    ``limits`` collection. The lazy expired-limit reset (which commits
    mid-enforcement and refetches through the same narrowed load) and the
    key-expiry rejection must behave exactly as with the full-graph load.
    """
    del async_client
    now = utcnow()

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        service = ApiKeysService(repo)
        created = await service.create_key(
            ApiKeyCreateData(
                name="narrowed-admission-load",
                allowed_models=None,
                expires_at=None,
                limits=[
                    LimitRuleInput(limit_type="total_tokens", limit_window="daily", max_value=50_000),
                ],
            )
        )
        limits = await repo.get_limits_by_key(created.id)
        assert len(limits) == 1
        # Exhausted AND expired: without the lazy reset the enforcement
        # would reject; the reset must zero the counter and advance reset_at.
        limits[0].current_value = 50_000
        limits[0].reset_at = now - timedelta(hours=2)
        await session.commit()

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        service = ApiKeysService(repo)
        reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
        assert reservation is not None
        assert reservation.has_applicable_limits is True

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(created.id)
        assert len(limits) == 1
        assert limits[0].reset_at > now
        reserved = await repo.get_usage_reservation(reservation.reservation_id)
        assert reserved is not None
        assert reserved.status == "reserved"
        assert limits[0].current_value == reserved.items[0].reserved_delta

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        # Fail-loud contract of the narrowed load: unlisted columns and the
        # assignment relationships raise instead of lazy loading.
        row = await repo.get_for_limit_enforcement(created.id)
        assert row is not None
        assert row.is_active is True
        assert row.expires_at is None
        assert len(row.limits) == 1
        with pytest.raises(sqlalchemy_exc.InvalidRequestError):
            _ = row.name
        with pytest.raises(sqlalchemy_exc.InvalidRequestError):
            _ = row.account_assignments

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        service = ApiKeysService(repo)
        await repo.update(created.id, expires_at=now - timedelta(minutes=1))
        with pytest.raises(ApiKeyInvalidError):
            await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")


@pytest.mark.asyncio
async def test_release_stale_usage_reservations_max_age_ceiling_beats_orphaned_heartbeat(async_client, monkeypatch):
    """Issue #1594: a leaked heartbeat keeps refreshing ``updated_at`` forever.

    Reservations older than the hard ``max_age_cutoff`` ceiling must be
    reclaimed even while their ``updated_at`` stays fresh.
    """
    del async_client
    now = utcnow()

    @contextlib.asynccontextmanager
    async def fake_sqlite_writer_section():
        yield

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        service = ApiKeysService(repo)
        created = await service.create_key(
            ApiKeyCreateData(
                name="orphaned-heartbeat-cleanup",
                allowed_models=None,
                expires_at=None,
                limits=[
                    LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=50_000),
                ],
            )
        )
        heartbeat_kept = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
        fresh = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
        assert heartbeat_kept is not None
        assert fresh is not None
        # An orphaned heartbeat keeps the reservation's updated_at current
        # even though it was created past the hard age ceiling.
        await session.execute(
            update(ApiKeyUsageReservation)
            .where(ApiKeyUsageReservation.id == heartbeat_kept.reservation_id)
            .values(created_at=now - timedelta(hours=25), updated_at=now)
        )
        await session.execute(
            update(ApiKeyUsageReservation)
            .where(ApiKeyUsageReservation.id == fresh.reservation_id)
            .values(created_at=now - timedelta(hours=1), updated_at=now)
        )
        await session.commit()

    async with SessionLocal() as session:
        monkeypatch.setattr(api_keys_repository_module, "sqlite_writer_section", fake_sqlite_writer_section)
        repo = ApiKeysRepository(session)
        released_count = await repo.release_stale_usage_reservations(
            cutoff=now - timedelta(hours=6),
            max_age_cutoff=now - timedelta(hours=24),
        )
        assert released_count == 1

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        heartbeat_kept_reservation = await repo.get_usage_reservation(heartbeat_kept.reservation_id)
        fresh_reservation = await repo.get_usage_reservation(fresh.reservation_id)
        assert heartbeat_kept_reservation is not None
        assert heartbeat_kept_reservation.status == "released"
        assert heartbeat_kept_reservation.items[0].actual_delta == 0
        assert fresh_reservation is not None
        assert fresh_reservation.status == "reserved"

        limits = await repo.get_limits_by_key(created.id)
        assert len(limits) == 1
        assert limits[0].current_value == fresh_reservation.items[0].reserved_delta


@pytest.mark.asyncio
async def test_release_stale_usage_reservations_uses_sqlite_writer_section(async_client, monkeypatch):
    del async_client
    entered = False

    @contextlib.asynccontextmanager
    async def fake_sqlite_writer_section():
        nonlocal entered
        entered = True
        yield

    monkeypatch.setattr(api_keys_repository_module, "sqlite_writer_section", fake_sqlite_writer_section)

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        released_count = await repo.release_stale_usage_reservations(cutoff=utcnow() - timedelta(hours=6))

    assert released_count == 0
    assert entered is True


@pytest.mark.asyncio
async def test_local_models_apply_optional_proxy_key(async_client):
    registry = get_model_registry()
    models = [_make_upstream_model(name, supported_in_api=True) for name in _TEST_MODELS[:2]]
    await registry.update({"plus": models, "pro": models})
    created = await async_client.post(
        "/api/api-keys/",
        json={"name": "optional-scope", "allowedModels": [_TEST_MODELS[0]]},
    )
    assert created.status_code == 200
    key = created.json()["key"]

    for bearer, expected in (
        (None, set(_TEST_MODELS[:2])),
        ("native-fixture-token", set(_TEST_MODELS[:2])),
        (key, {_TEST_MODELS[0]}),
    ):
        headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
        listed = await async_client.get("/v1/models", headers=headers)
        assert listed.status_code == 200
        assert {item["id"] for item in listed.json()["data"]} == expected

    invalid = await async_client.get("/v1/models", headers={"Authorization": "Bearer sk-clb-invalid"})
    assert invalid.status_code == 401


@pytest.mark.asyncio
async def test_allowed_but_unsupported_model_is_not_exposed(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(_TEST_MODELS[0], supported_in_api=True),
        _make_upstream_model(_HIDDEN_MODEL, supported_in_api=False),
    ]
    await registry.update({"plus": models, "pro": models})

    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "allowed-hidden",
            "allowedModels": [_TEST_MODELS[0], _HIDDEN_MODEL],
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]

    listed = await async_client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert listed.status_code == 200
    ids = {item["id"] for item in listed.json()["data"]}
    assert _TEST_MODELS[0] in ids
    assert _HIDDEN_MODEL not in ids


# ---------------------------------------------------------------------------
# Reservation lifecycle regression tests (fix-api-key-reservation-leak)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_401_retry_success_finalizes_once(async_client, monkeypatch):
    """401 refresh retry 성공 시 finalize 1회만 호출되어 usage가 정확히 반영된다."""
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "stream-401-retry",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1000},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_401_retry", "acc-401-retry@example.com")

    call_count = {"value": 0}

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        call_count["value"] += 1
        if call_count["value"] == 1:
            raise ProxyResponseError(
                401,
                {"error": {"message": "unauthorized", "type": "auth_error", "code": "unauthorized"}},
            )
        usage = {"input_tokens": 20, "output_tokens": 10}
        event = {"type": "response.completed", "response": {"id": "resp_retry", "usage": usage}}
        yield f"data: {json.dumps(event)}\n\n"

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None):
        if force:
            account.chatgpt_account_id = "acc_401_retry_refreshed"
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh", fake_ensure_fresh)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": _TEST_MODELS[0], "instructions": "hi", "input": [], "stream": True},
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    assert call_count["value"] == 2  # first failed, second succeeded

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 30  # 20 input + 10 output, finalized once


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["stream", "collect", "compact", "transcribe"])
async def test_rate_limit_header_failure_releases_reservation_once(
    async_client,
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
) -> None:
    await _populate_test_registry()
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": f"header-failure-{surface}",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 50_000},
            ],
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]
    key_id = created.json()["id"]

    release_calls: list[str] = []
    upstream_calls: list[str] = []
    original_release_reservation = proxy_api._release_reservation

    async def fail_rate_limit_headers(_service) -> dict[str, str]:
        raise RuntimeError("injected rate-limit header failure")

    async def release_reservation(reservation) -> None:
        assert reservation is not None
        release_calls.append(reservation.reservation_id)
        await original_release_reservation(reservation)

    def unexpected_stream(*_args, **_kwargs):
        upstream_calls.append("stream")
        raise AssertionError("stream transport must not start")

    async def unexpected_compact(*_args, **_kwargs):
        upstream_calls.append("compact")
        raise AssertionError("compact transport must not start")

    async def unexpected_transcribe(*_args, **_kwargs):
        upstream_calls.append("transcribe")
        raise AssertionError("transcribe transport must not start")

    monkeypatch.setattr(proxy_module.ProxyService, "rate_limit_headers", fail_rate_limit_headers)
    monkeypatch.setattr(proxy_api, "_release_reservation", release_reservation)
    monkeypatch.setattr(proxy_module.ProxyService, "stream_responses", unexpected_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "stream_http_responses", unexpected_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "compact_responses", unexpected_compact)
    monkeypatch.setattr(proxy_module.ProxyService, "transcribe", unexpected_transcribe)

    headers = {"Authorization": f"Bearer {key}"}
    with pytest.raises(RuntimeError, match="injected rate-limit header failure"):
        if surface == "stream":
            await async_client.post(
                "/backend-api/codex/responses",
                headers=headers,
                json={"model": _TEST_MODELS[0], "instructions": "hi", "input": [], "stream": True},
            )
        elif surface == "collect":
            await async_client.post(
                "/v1/responses",
                headers=headers,
                json={"model": _TEST_MODELS[0], "instructions": "hi", "input": [], "stream": False},
            )
        elif surface == "compact":
            await async_client.post(
                "/v1/responses/compact",
                headers=headers,
                json={"model": _TEST_MODELS[0], "instructions": "hi", "input": []},
            )
        else:
            await async_client.post(
                "/backend-api/transcribe",
                headers=headers,
                files={"file": ("sample.wav", b"\x00\x01\x02", "audio/wav")},
            )

    assert upstream_calls == []
    assert len(release_calls) == 1

    async with SessionLocal() as session:
        reservations = (
            (await session.execute(select(ApiKeyUsageReservation).where(ApiKeyUsageReservation.api_key_id == key_id)))
            .scalars()
            .all()
        )
        assert len(reservations) == 1
        assert release_calls == [reservations[0].id]
        assert reservations[0].status == "released"

        limits = await ApiKeysRepository(session).get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 0


@pytest.mark.asyncio
async def test_stream_no_accounts_releases_reservation(async_client, monkeypatch):
    """no_accounts 즉시 종료 시 reservation이 release되어 quota가 원복된다."""
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "stream-no-accounts",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 100},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    # Intentionally NOT importing any accounts → no_accounts path

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": _TEST_MODELS[0], "instructions": "hi", "input": [], "stream": True},
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]
        assert any("no_accounts" in line for line in lines)

    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 0  # reservation released


@pytest.mark.asyncio
async def test_compact_unexpected_exception_releases_reservation(async_client, monkeypatch):
    """compact에서 ProxyResponseError 외 일반 예외 발생 시 reservation이 release된다."""
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "compact-unexpected-error",
            "limits": [
                {"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 100},
            ],
        },
    )
    assert created.status_code == 200
    payload = created.json()
    key = payload["key"]
    key_id = payload["id"]

    await _import_account(async_client, "acc_compact_unexpected", "compact-unexpected@example.com")

    async def raising_compact(_payload, _headers, _access_token, _account_id):
        raise RuntimeError("unexpected internal error")

    monkeypatch.setattr(proxy_module, "core_compact_responses", raising_compact)

    # ASGITransport propagates unhandled exceptions directly in tests
    with pytest.raises(RuntimeError, match="unexpected internal error"):
        await async_client.post(
            "/v1/responses/compact",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": _TEST_MODELS[0], "instructions": "hi", "input": []},
        )

    # Despite the unhandled exception, the finally block should have released the reservation
    async with SessionLocal() as session:
        repo = ApiKeysRepository(session)
        limits = await repo.get_limits_by_key(key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 0  # reservation released despite unexpected error


@pytest.mark.asyncio
async def test_stream_without_api_key_auth_skips_settlement(async_client, monkeypatch):
    """API key auth 비활성 시 정산 로직이 스킵되고 에러 없이 동작한다."""
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": False,
        },
    )
    assert enable.status_code == 200

    await _import_account(async_client, "acc_no_auth", "no-auth@example.com")

    async def fake_stream(_payload, _headers, _access_token, _account_id, base_url=None, raise_for_status=False):
        usage = {"input_tokens": 10, "output_tokens": 5}
        event = {"type": "response.completed", "response": {"id": "resp_no_auth", "usage": usage}}
        yield f"data: {json.dumps(event)}\n\n"

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={"model": _TEST_MODELS[0], "instructions": "hi", "input": [], "stream": True},
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]
        assert len(lines) >= 1  # stream completed without error


@pytest.mark.asyncio
async def test_pool_share_tracks_scope_and_blocks_proxy(async_client):
    first = await _import_account(async_client, "pool-a", "pool-a@example.com")
    second = await _import_account(async_client, "pool-b", "pool-b@example.com")
    rule = {
        "limitType": "total_tokens",
        "limitWindow": "5h",
        "maxValue": 900,
        "poolShare": {"percent": 50, "capacityByPlan": {"plus": 1000}},
    }
    created = await async_client.post("/api/api-keys/", json={"name": "pooled", "limits": [rule]})
    assert created.status_code == 200
    key = created.json()
    assert key["limits"][0]["poolShare"] == rule["poolShare"]
    headers = {"Authorization": f"Bearer {key['key']}"}

    async def maximum():
        response = await async_client.get("/v1/usage", headers=headers)
        assert response.status_code == 200
        return response.json()["limits"][0]["max_value"]

    assert await maximum() == 900
    async with SessionLocal() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        reservation = await service.enforce_limits_for_request(key["id"], request_model="gpt-5")
        assert reservation is not None
        await service.finalize_usage_reservation(
            reservation.reservation_id, model="gpt-5", input_tokens=300, output_tokens=200
        )
    url = f"/api/api-keys/{key['id']}"
    edited = await async_client.patch(url, json={"assignedAccountIds": [first]})
    assert edited.status_code == 200
    assert await maximum() == 500
    for path in ("/v1/responses/compact", "/backend-api/codex/responses/compact"):
        blocked = await async_client.post(
            path, headers=headers, json={"model": "gpt-5", "instructions": "hi", "input": []}
        )
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == "rate_limit_exceeded"
    assert (await async_client.patch(url, json={"assignedAccountIds": [first, second]})).status_code == 200
    assert await maximum() == 900


@pytest.mark.asyncio
async def test_pool_share_concurrent_reservations_and_independent_windows(async_client):
    await _import_account(async_client, "pool", "pool@example.com")
    rules = [
        {
            "limitType": "total_tokens",
            "limitWindow": window,
            "maxValue": 10000,
            "poolShare": {"percent": 50, "capacityByPlan": {"plus": capacity}},
        }
        for window, capacity in [("5h", 200), ("7d", 400)]
    ]
    key = (await async_client.post("/api/api-keys/", json={"name": "shared", "limits": rules})).json()

    async def reserve():
        async with SessionLocal() as session:
            service = ApiKeysService(ApiKeysRepository(session))
            try:
                return await service.enforce_limits_for_request(key["id"], request_model="gpt-5")
            except ApiKeyRateLimitExceededError:
                return None

    held = [r for r in await asyncio.gather(reserve(), reserve()) if r is not None]
    assert len(held) == 1
    async with SessionLocal() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        await service.release_usage_reservation(held[0].reservation_id)
        for _ in range(2):
            request = await reserve()
            assert request is not None
            await service.finalize_usage_reservation(
                request.reservation_id, model="gpt-5", input_tokens=80, output_tokens=20
            )
            assert await reserve() is None
            await session.execute(
                update(ApiKeyLimit)
                .where(ApiKeyLimit.api_key_id == key["id"], ApiKeyLimit.limit_window == LimitWindow.FIVE_HOURS)
                .values(reset_at=utcnow() - timedelta(seconds=1))
            )
            await session.commit()
        assert await reserve() is None
    url = f"/api/api-keys/{key['id']}"
    legacy = [{k: v for k, v in rule.items() if k != "poolShare"} for rule in rules]
    edited = (await async_client.patch(url, json={"limits": legacy})).json()
    assert all(limit["poolShare"]["percent"] == 50 for limit in edited["limits"])
    assert await reserve() is None
    cleared = (await async_client.patch(url, json={"limits": [{**rule, "poolShare": None} for rule in legacy]})).json()
    assert all("poolShare" not in limit for limit in cleared["limits"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"poolShare": {"percent": 101, "capacityByPlan": {"plus": 100}}},
        {"poolShare": {"percent": 0, "capacityByPlan": {"plus": 100}}},
        {"poolShare": {"percent": 50, "capacityByPlan": {"plus": -1}}},
        {"poolShare": {"percent": 50, "capacityByPlan": {}}},
        {"limitType": "credits"},
        {"modelFilter": "gpt-5"},
        {"limitWindow": "monthly"},
    ],
)
async def test_pool_share_invalid_rules(async_client, override):
    rule = {
        "limitType": "total_tokens",
        "limitWindow": "5h",
        "maxValue": 1000,
        "poolShare": {"percent": 50, "capacityByPlan": {"plus": 100}},
        **override,
    }
    result = await async_client.post("/api/api-keys/", json={"name": "invalid", "limits": [rule]})
    assert result.status_code in (400, 422)


@pytest.mark.asyncio
async def test_pool_share_cost_uses_eligible_plans_and_rejects_unpriced_models(async_client):
    first = await _import_account(async_client, "a", "a@example.com")
    second = await _import_account(async_client, "b", "b@example.com")
    rule = {
        "limitType": "cost_usd",
        "limitWindow": "7d",
        "maxValue": 1000000,
        "poolShare": {"percent": 50, "capacityByPlan": {"plus": 101, "pro": 300}},
    }
    key = (await async_client.post("/api/api-keys/", json={"name": "cost", "limits": [rule]})).json()
    async with SessionLocal() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        await session.execute(
            update(Account).where(Account.id == first).values(plan_type="pro", status=AccountStatus.RATE_LIMITED)
        )
        await session.commit()

        async def maximum():
            usage = await service.get_key_usage_summary_for_self(key["id"])
            assert usage is not None
            return usage.limits[0].max_value

        assert await maximum() == 200
        with pytest.raises(ApiKeyRateLimitExceededError, match="priced model"):
            await service.enforce_limits_for_request(key["id"], request_model="unpriced-model")
        request = await service.enforce_limits_for_request(key["id"], request_model="gpt-5")
        assert request is not None
        await service.finalize_usage_reservation(
            request.reservation_id, model="gpt-5", input_tokens=20, output_tokens=0, cost_microdollars=50
        )
        await session.execute(update(Account).where(Account.id == first).values(status=AccountStatus.REAUTH_REQUIRED))
        await session.commit()
        assert await maximum() == 50
        with pytest.raises(ApiKeyRateLimitExceededError):
            await service.enforce_limits_for_request(key["id"], request_model="gpt-5")
        await session.execute(update(Account).where(Account.id == second).values(plan_type="unknown"))
        await session.commit()
        assert await maximum() == 0


@pytest.mark.asyncio
async def test_pool_share_cost_exempts_metadata_requests_and_honors_explicit_price_flag(async_client):
    await _import_account(async_client, "meta-a", "meta-a@example.com")
    rule = {
        "limitType": "cost_usd",
        "limitWindow": "7d",
        "maxValue": 1000,
        "poolShare": {"percent": 100, "capacityByPlan": {"plus": 100}},
    }
    key = (await async_client.post("/api/api-keys/", json={"name": "meta-cost", "limits": [rule]})).json()
    async with SessionLocal() as session:
        service = ApiKeysService(ApiKeysRepository(session))

        # File metadata requests use synthetic unpriced model names and must pass while under ceiling.
        for model in ("files-create", "files-finalize"):
            meta_reservation = await service.enforce_limits_for_request(
                key["id"],
                request_model=model,
                request_is_metadata=True,
            )
            assert meta_reservation is not None
            await service.release_usage_reservation(meta_reservation.reservation_id)

        # Explicit source-pricing authority overrides the global OpenAI catalog in both directions.
        source_priced = await service.enforce_limits_for_request(
            key["id"],
            request_model="custom-source-model",
            request_model_priced=True,
        )
        assert source_priced is not None
        await service.release_usage_reservation(source_priced.reservation_id)

        with pytest.raises(ApiKeyRateLimitExceededError, match="priced model"):
            await service.enforce_limits_for_request(
                key["id"],
                request_model="gpt-5",
                request_model_priced=False,
            )

        # Metadata requests remain blocked once the cost ceiling is exhausted.
        spending = await service.enforce_limits_for_request(key["id"], request_model="gpt-5")
        assert spending is not None
        await service.finalize_usage_reservation(
            spending.reservation_id, model="gpt-5", input_tokens=20, output_tokens=0, cost_microdollars=100
        )
        with pytest.raises(ApiKeyRateLimitExceededError):
            await service.enforce_limits_for_request(
                key["id"],
                request_model="files-create",
                request_is_metadata=True,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_mode", ["enforced", "allowed"])
async def test_api_key_persistent_normalizes_configuration_update_to_disabled_on_wire(
    async_client,
    monkeypatch,
    policy_mode: str,
):
    enable = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert enable.status_code == 200

    key_body = (
        {"name": f"persistent-update-{policy_mode}", "enforcedReasoningEffort": "persistent"}
        if policy_mode == "enforced"
        else {"name": f"persistent-update-{policy_mode}", "allowedReasoningEfforts": ["low", "persistent"]}
    )
    created = await async_client.post("/api/api-keys/", json=key_body)
    assert created.status_code == 200
    created_json = created.json()
    key = created_json["key"]
    key_id = created_json["id"]

    await _import_account(
        async_client,
        f"acc_persistent_update_{policy_mode}",
        f"persistent-update-{policy_mode}@example.com",
    )

    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        seen_payload["input"] = payload.input
        seen_payload["to_payload"] = payload.to_payload()
        seen_payload["client_update_effort"] = payload._codex_lb_configuration_update_effort
        yield (
            'data: {"type":"response.completed","response":'
            '{"id":"resp_persistent_update","usage":{"input_tokens":1,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {key}"},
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
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    wire_payload = cast("dict[str, object]", seen_payload["to_payload"])
    assert wire_payload["reasoning"] == {"effort": "disabled"}
    assert wire_payload["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "start"}]},
        {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
        {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
    ]
    assert seen_payload["input"] == wire_payload["input"]
    assert seen_payload["client_update_effort"] == "persistent"

    # Stored API key retains client-plane "persistent" semantics.
    keys_resp = await async_client.get("/api/api-keys/")
    assert keys_resp.status_code == 200
    stored_key = next(item for item in keys_resp.json() if item["id"] == key_id)
    if policy_mode == "enforced":
        assert stored_key["enforcedReasoningEffort"] == "persistent"
    else:
        assert stored_key["allowedReasoningEfforts"] == ["low", "persistent"]

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).order_by(RequestLog.requested_at.desc()))
        latest_log = result.scalars().first()
    assert latest_log is not None
    assert latest_log.reasoning_effort == "disabled"
