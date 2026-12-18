from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256

import pytest

from app.core.openai.model_registry import ModelRegistryExport, ReasoningLevel, UpstreamModel, get_model_registry
from app.core.types import JsonValue
from app.modules.proxy import api as proxy_api

pytestmark = pytest.mark.integration

BOOTSTRAP_MODEL_SLUGS = {
    "gpt-6-astra",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
    "gpt-5.4",
    "gpt-5.4-mini",
    "gpt-5.3-codex",
    "gpt-5.3-codex-spark",
    "gpt-5.2",
    "codex-auto-review",
}

EXPECTED_CORE_MODEL_PLANS = {
    "plus",
    "pro",
    "prolite",
    "team",
    "business",
    "enterprise",
    "edu",
    "education",
    "go",
    "hc",
    "finserv",
    "quorum",
    "self_serve_business_prolite",
    "self_serve_business_usage_based",
    "enterprise_cbp_usage_based",
}

EXPECTED_BOOTSTRAP_MINIMAL_CLIENT_VERSIONS = {
    "gpt-6-astra": "0.153.0",
    "gpt-5.6-sol": "0.144.0",
    "gpt-5.6-terra": "0.144.0",
    "gpt-5.6-luna": "0.144.0",
    "gpt-5.5": "0.124.0",
    "gpt-5.4": "0.98.0",
    "gpt-5.4-mini": "0.98.0",
    "gpt-5.3-codex": "0.98.0",
    "gpt-5.3-codex-spark": "0.100.0",
    "gpt-5.2": "0.0.1",
    "codex-auto-review": "0.98.0",
}


def _make_upstream_model(
    slug: str,
    *,
    supported_in_api: bool = True,
    base_instructions: str = "",
    raw: dict[str, JsonValue] | None = None,
) -> UpstreamModel:
    default_raw: dict[str, JsonValue] = {
        "shell_type": "shell_command",
        "visibility": "list",
        "availability_nux": None,
    }
    return UpstreamModel(
        slug=slug,
        display_name=slug,
        description=f"Test model {slug}",
        context_window=272000,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(ReasoningLevel(effort="medium", description="default"),),
        default_reasoning_level="medium",
        supports_reasoning_summaries=True,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=supported_in_api,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"plus", "pro"}),
        base_instructions=base_instructions,
        raw=raw or default_raw,
    )


async def _populate_test_registry() -> None:
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-5.3-codex"),
    ]
    await registry.update({"plus": models, "pro": models})


def _notes_model(slug: str, *, visibility: str = "list") -> UpstreamModel:
    return _make_upstream_model(
        slug,
        raw={
            "shell_type": "shell_command",
            "visibility": visibility,
            "supports_streaming": True,
            "supports_experimental_context": False,
            "model_messages": {
                "other_message": "preserve",
                "token_budget": {
                    "enabled": False,
                    "use_history_notes_extension": False,
                    "reminder_threshold_tokens": 6144,
                    "reminder_message_template": "Remaining: {n_remaining}",
                    "guidance_message": "Keep progress notes.",
                    "auto_compact_fallback_prompt": "Save progress.",
                    "auto_compact_fallback_buffer_tokens": 16384,
                    "future_field": {"keep": True},
                },
            },
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/models", "/v1/models?client_version=0.156.0"])
async def test_astra_notes_catalog_is_per_key_and_tracks_edits(async_client, path):
    models = [_notes_model(slug) for slug in ("gpt-6-astra", "gpt-6-sol", "gpt-6-luna")]
    original = deepcopy(models[0].raw)
    await get_model_registry().update({"plus": models})
    enabled = await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    assert enabled.status_code == 200

    opted_in = await async_client.post("/api/api-keys/", json={"name": "notes", "autoEnableAstraNotes": True})
    ordinary = await async_client.post("/api/api-keys/", json={"name": "ordinary"})
    assert opted_in.status_code == ordinary.status_code == 200
    key = opted_in.json()
    headers = {"Authorization": f"Bearer {key['key']}"}
    other_headers = {"Authorization": f"Bearer {ordinary.json()['key']}"}
    generic_before = (await async_client.get("/v1/models", headers=headers)).json()

    response = await async_client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-cache"
    assert response.headers["vary"] == "Authorization"
    entries = {m["slug"]: m for m in response.json()["models"]}
    expected = deepcopy(original["model_messages"])
    assert isinstance(expected, dict)
    budget = expected["token_budget"]
    assert isinstance(budget, dict)
    budget.update(enabled=True, use_history_notes_extension=True)
    assert entries["gpt-6-astra"]["supports_experimental_context"] is True
    assert entries["gpt-6-astra"]["model_messages"] == expected
    for slug in ("gpt-6-sol", "gpt-6-luna"):
        assert entries[slug]["model_messages"] == original["model_messages"]
        assert entries[slug]["supports_experimental_context"] is False
    assert models[0].raw == original

    other = await async_client.get(path, headers=other_headers)
    other_astra = next(m for m in other.json()["models"] if m["slug"] == "gpt-6-astra")
    assert other_astra["model_messages"] == original["model_messages"]
    updated = await async_client.patch(f"/api/api-keys/{key['id']}", json={"autoEnableAstraNotes": False})
    assert updated.status_code == 200
    assert updated.json()["autoEnableAstraNotes"] is False
    restored = await async_client.get(path, headers=headers)
    assert restored.json() == other.json()
    generic_after = (await async_client.get("/v1/models", headers=headers)).json()
    for catalog in (generic_before, generic_after):
        for model in catalog["data"]:
            model.pop("created")
    assert generic_after == generic_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["hidden", "disallowed", "hidden_by_key", "enforced_other", "external", "retained", "missing"]
)
async def test_astra_notes_opt_in_preserves_model_restrictions(async_client, monkeypatch, case):
    astra = _notes_model("gpt-6-astra", visibility="hide" if case == "hidden" else "list")
    native = [_notes_model("gpt-6-sol")]
    registry = get_model_registry()
    if case == "retained":
        await registry.update({"plus": [*native, astra]})
    if case not in ("external", "retained", "missing"):
        native.append(astra)
    await registry.update({"plus": native})
    if case == "missing":
        # Bootstrap metadata otherwise supplies a hidden Astra entry.
        state = await registry.export_state()
        await registry.import_state(
            ModelRegistryExport(snapshot=state.snapshot, metadata_models={model.slug: model for model in native}),
            content_hash="catalog-without-astra",
        )
    if case == "external":

        async def sources(*args, **kwargs):
            return [astra]

        monkeypatch.setattr(proxy_api, "_list_enabled_source_catalog_models", sources)
    assert (await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})).status_code == 200
    payload = {"name": case, "autoEnableAstraNotes": True}
    if case in ("disallowed", "hidden_by_key"):
        payload["allowedModels"] = ["gpt-6-sol"]
        payload["applyToCodexModel"] = case == "hidden_by_key"
    if case == "enforced_other":
        payload["enforcedModel"] = "gpt-6-sol"
    created = await async_client.post("/api/api-keys/", json=payload)
    assert created.status_code == 200
    response = await async_client.get(
        "/backend-api/codex/models", headers={"Authorization": f"Bearer {created.json()['key']}"}
    )
    assert response.status_code == 200
    entries = [m for m in response.json()["models"] if m["slug"] == "gpt-6-astra"]
    if case in ("disallowed", "enforced_other", "missing"):
        assert entries == []
    else:
        assert len(entries) == 1
        assert entries[0]["supports_experimental_context"] is False
        assert entries[0]["model_messages"] == astra.raw["model_messages"]
        if case != "external":
            assert entries[0]["visibility"] == "hide"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/models", "/v1/models/gpt-5.2", "/backend-api/codex/models"])
async def test_models_routes_release_reservation_when_catalog_read_fails(async_client, monkeypatch, path):
    """Both public model routes settle their reservation on a catalog failure."""
    released: list[str] = []

    async def enforce(*args, **kwargs):
        del args, kwargs
        return type("Reservation", (), {"reservation_id": "models-route-failure"})()

    async def release(reservation):
        released.append(reservation.reservation_id)

    async def boom(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("model_sources catalog read failed")

    monkeypatch.setattr(proxy_api, "_enforce_request_limits", enforce)
    monkeypatch.setattr(proxy_api, "_release_reservation_deferring_cancellation", release)
    monkeypatch.setattr(proxy_api, "_list_enabled_source_catalog_models", boom)

    with pytest.raises(RuntimeError, match="catalog read failed"):
        await async_client.get(path)

    assert released == ["models-route-failure"]


async def _create_model_source(
    async_client,
    *,
    name: str,
    model: str,
    supports_responses: bool = False,
    supports_streaming: bool = True,
    context_window: int | None = 8192,
    raw_metadata_json: str | None = None,
) -> str:
    model_payload: dict[str, object] = {
        "model": model,
        "displayName": model,
        "maxOutputTokens": 1024,
        "supportsStreaming": supports_streaming,
        "supportsTools": True,
        "supportsVision": False,
    }
    if context_window is not None:
        model_payload["contextWindow"] = context_window
    if raw_metadata_json is not None:
        model_payload["rawMetadataJson"] = raw_metadata_json
    response = await async_client.post(
        "/api/model-sources/",
        json={
            "name": name,
            "baseUrl": f"https://{name}.example.invalid/v1",
            "apiKey": f"token-{name}",
            "supportsChatCompletions": True,
            "supportsResponses": supports_responses,
            "models": [model_payload],
        },
    )
    assert response.status_code == 200
    return response.json()["id"]


@pytest.mark.asyncio
async def test_v1_models_list(async_client):
    await _populate_test_registry()
    resp = await async_client.get("/v1/models")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["object"] == "list"
    data = payload["data"]
    assert isinstance(data, list)
    ids = {item["id"] for item in data}
    assert "gpt-5.2" in ids
    assert "gpt-5.3-codex" in ids
    custom_items = [item for item in data if item["id"] in {"gpt-5.2", "gpt-5.3-codex"}]
    for item in custom_items:
        assert item["object"] == "model"
        assert item["owned_by"] == "codex-lb"
        assert "metadata" in item
        assert item["api_types"] == ["chat_completions"]
        assert item["capabilities"]["context_length"] == item["metadata"]["input_context_window"]
        assert item["capabilities"]["supports_tool_use"] is True
        assert item["capabilities"]["supports_streaming"] is True
        assert item["capabilities"]["output_modalities"] == ["text"]
        assert item["contextLength"] == item["metadata"]["input_context_window"]
        assert item["context_length"] == item["metadata"]["input_context_window"]
        assert item["supportsReasoning"] is True
        assert item["supports_reasoning"] is True
        assert item["supportsImages"] is True
        assert item["supports_images"] is True
        assert item["supportsVision"] is True
        assert item["supports_vision"] is True


@pytest.mark.asyncio
async def test_v1_models_with_client_version_returns_codex_catalog(async_client):
    """Codex clients configured via `openai_base_url` fetch `<base>/models` with a
    `client_version` query parameter and can only parse the Codex catalog shape;
    the OpenAI-compatible list shape makes them silently fall back to bundled
    model metadata."""
    await _populate_test_registry()
    resp = await async_client.get("/v1/models", params={"client_version": "0.144.1"})
    assert resp.status_code == 200
    payload = resp.json()
    assert "models" in payload
    slugs = {entry["slug"] for entry in payload["models"]}
    assert "gpt-5.2" in slugs
    codex_resp = await async_client.get("/backend-api/codex/models")
    assert codex_resp.status_code == 200
    assert payload == codex_resp.json()


@pytest.mark.asyncio
async def test_v1_models_with_client_version_includes_model_messages(async_client):
    """The Codex model picker needs `model_messages` from the live catalog to
    display models absent from its bundled metadata; the catalog served on the
    `client_version` path must preserve the field verbatim."""
    registry = get_model_registry()
    model_messages: dict[str, JsonValue] = {
        "instructions_template": "You are a coding assistant.",
        "instructions_variables": {"personality_default": ""},
        "approvals": None,
    }
    models = [
        _make_upstream_model(
            "gpt-5.3-codex",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
                "model_messages": model_messages,
            },
        ),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/v1/models", params={"client_version": "0.144.1"})
    assert resp.status_code == 200
    entries = {entry["slug"]: entry for entry in resp.json()["models"]}
    assert entries["gpt-5.3-codex"]["model_messages"] == model_messages


@pytest.mark.parametrize("path", ["/backend-api/codex/models", "/v1/models?client_version=0.153.0"])
@pytest.mark.asyncio
async def test_bootstrap_astra_preserves_pinned_model_messages(async_client, path):
    get_model_registry()._snapshot = None
    response = await async_client.get(path)
    assert response.status_code == 200
    entries = {entry["slug"]: entry for entry in response.json()["models"]}
    astra = entries["gpt-6-astra"]
    messages = astra["model_messages"]
    canonical = json.dumps(messages, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert sha256(canonical.encode()).hexdigest() == "b2a7764e8e4966f865ca68fc8ff5ed992a9dfb81f42d6cdf75c7e9b9faf8f779"
    assert astra["base_instructions"] == messages["instructions_template"]
    assert "model_messages" not in entries["gpt-5.6-sol"]


@pytest.mark.asyncio
async def test_v1_models_with_empty_client_version_keeps_openai_shape(async_client):
    await _populate_test_registry()
    resp = await async_client.get("/v1/models?client_version=")
    assert resp.status_code == 200
    assert resp.json()["object"] == "list"


@pytest.mark.asyncio
async def test_v1_models_uses_bootstrap_models_when_registry_not_populated(async_client):
    registry = get_model_registry()
    registry._snapshot = None
    resp = await async_client.get("/v1/models")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["object"] == "list"
    ids = {item["id"] for item in payload["data"]}
    assert ids == BOOTSTRAP_MODEL_SLUGS
    assert "gpt-5.5-pro" not in ids

    # The raised GPT-5.6 ceiling is a Codex-native field. /v1 input budgets
    # stay on ``context_window`` so OpenAI-compatible clients keep packing to
    # the 272k default instead of the 872k ``max_context_window`` ceiling.
    entries = {item["id"]: item for item in payload["data"]}
    astra = entries["gpt-6-astra"]
    assert astra["metadata"]["context_window"] == 272_000
    assert astra["metadata"]["input_context_window"] == 272_000
    assert astra["capabilities"]["context_length"] == 272_000
    assert astra["context_length"] == 272_000
    assert astra["contextLength"] == 272_000
    for slug in ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"):
        entry = entries[slug]
        assert entry["metadata"]["context_window"] == 272_000
        assert entry["metadata"]["input_context_window"] == 272_000
        assert entry["capabilities"]["context_length"] == 272_000
        assert entry["context_length"] == 272_000
        assert entry["contextLength"] == 272_000


@pytest.mark.asyncio
async def test_backend_codex_models_uses_bootstrap_upstream_metadata(async_client):
    registry = get_model_registry()
    registry._snapshot = None

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    entries = {entry["slug"]: entry for entry in resp.json()["models"]}

    assert set(entries) == set(EXPECTED_BOOTSTRAP_MINIMAL_CLIENT_VERSIONS)
    for slug, expected_version in EXPECTED_BOOTSTRAP_MINIMAL_CLIENT_VERSIONS.items():
        assert entries[slug]["minimal_client_version"] == expected_version
        assert entries[slug]["shell_type"] == "shell_command"
        assert isinstance(entries[slug]["experimental_supported_tools"], list)
        assert entries[slug]["truncation_policy"]["mode"] in {"bytes", "tokens"}
        assert isinstance(entries[slug]["truncation_policy"]["limit"], int)

    astra = entries["gpt-6-astra"]
    assert astra["display_name"] == "GPT-6-Astra"
    assert sha256(astra["base_instructions"].encode()).hexdigest() == (
        "35bd51b5f577cb7b24cd5f4629e49e37cb724ab57754ce6f8f202001635bab8a"
    )
    assert astra["context_window"] == 272_000
    assert astra["max_context_window"] == 872_000
    assert astra["default_reasoning_level"] == "low"
    assert {level["effort"] for level in astra["supported_reasoning_levels"]} == {
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
    }
    assert astra["prefer_websockets"] is True
    assert astra["tool_mode"] == "code_mode_only"
    assert astra["multi_agent_version"] == "v2"
    assert astra["use_responses_lite"] is True
    assert astra["supports_reasoning_effort_updates"] is True
    assert astra["supports_experimental_context"] is False
    assert {"promax", "ent26"} <= set(astra["available_in_plans"])
    assert astra["default_service_tier"] is None
    assert astra["service_tiers"] == [{"id": "priority", "name": "Fast", "description": "2x speed, increased usage"}]
    assert astra["additional_speed_tiers"] == ["fast"]

    sol = entries["gpt-5.6-sol"]
    assert sol["display_name"] == "GPT-5.6-Sol"
    assert sol["context_window"] == 272_000
    assert sol["default_reasoning_level"] == "low"
    assert {level["effort"] for level in sol["supported_reasoning_levels"]} == {
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
    }
    assert sol["additional_speed_tiers"] == ["fast"]

    terra = entries["gpt-5.6-terra"]
    assert terra["default_reasoning_level"] == "medium"
    assert {level["effort"] for level in terra["supported_reasoning_levels"]} == {
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
    }

    luna = entries["gpt-5.6-luna"]
    assert luna["default_reasoning_level"] == "medium"
    assert {level["effort"] for level in luna["supported_reasoning_levels"]} == {
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    }

    # Reproducible upstream catalog evidence:
    # codex-rs/models-manager/models.json at rust-v0.145.0, except
    # ``max_context_window``: raised to 872000 in openai/codex commit
    # 2eee483e49f88b868f67364134a658b3298e6c14 (openai/codex#39102), which no
    # rust-v* release tag carries yet.
    for gpt56 in (sol, terra, luna):
        assert gpt56["minimal_client_version"] == "0.144.0"
        assert gpt56["context_window"] == 272_000
        assert gpt56["tool_mode"] == "code_mode_only"
        assert gpt56["use_responses_lite"] is True
        assert gpt56["apply_patch_tool_type"] == "freeform"
        assert gpt56["web_search_tool_type"] == "text_and_image"
        assert gpt56["truncation_policy"] == {"mode": "tokens", "limit": 10_000}
        assert gpt56["default_reasoning_summary"] == "none"
        assert gpt56["reasoning_summary_format"] == "experimental"
        assert gpt56["comp_hash"] == "3000"
        assert gpt56["experimental_supported_tools"] == []
        assert gpt56["max_context_window"] == 872_000
        assert gpt56["max_context_window"] > gpt56["context_window"]
        assert gpt56["service_tiers"] == [
            {"id": "priority", "name": "Fast", "description": "1.5x speed, increased usage"}
        ]
        assert {"edu_plus", "edu_pro", "enterprise_cbp_automation", "sci"} <= set(gpt56["available_in_plans"])
    assert sol["multi_agent_version"] == "v2"
    assert terra["multi_agent_version"] == "v2"
    assert luna["multi_agent_version"] == "v1"
    assert "most capable model yet" in sol["availability_nux"]["message"]
    assert terra["availability_nux"] is None
    assert luna["availability_nux"] is None

    gpt54 = entries["gpt-5.4"]
    assert gpt54["minimal_client_version"] == "0.98.0"
    assert gpt54["max_context_window"] == 1_000_000
    assert set(gpt54["available_in_plans"]) == EXPECTED_CORE_MODEL_PLANS

    mini = entries["gpt-5.4-mini"]
    assert mini["prefer_websockets"] is True
    assert mini["default_verbosity"] == "medium"
    assert mini["minimal_client_version"] == "0.98.0"
    assert {level["effort"] for level in mini["supported_reasoning_levels"]} == {"low", "medium", "high", "xhigh"}

    spark = entries["gpt-5.3-codex-spark"]
    assert spark["context_window"] == 128_000
    assert spark["minimal_client_version"] == "0.100.0"
    assert spark["supported_in_api"] is True

    auto_review = entries["codex-auto-review"]
    assert auto_review["visibility"] == "hide"
    assert auto_review["shell_type"] == "shell_command"
    assert auto_review["max_context_window"] == 1_000_000
    assert auto_review["minimal_client_version"] == "0.98.0"
    assert set(auto_review["available_in_plans"]) == EXPECTED_CORE_MODEL_PLANS
    assert set(entries["gpt-5.3-codex"]["available_in_plans"]) == EXPECTED_CORE_MODEL_PLANS


@pytest.mark.asyncio
async def test_v1_models_excludes_supported_in_api_false_models(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-5.3-codex"),
        _make_upstream_model("gpt-hidden", supported_in_api=False),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/v1/models")
    assert resp.status_code == 200
    ids = {item["id"] for item in resp.json()["data"]}
    assert "gpt-5.2" in ids
    assert "gpt-5.3-codex" in ids
    assert "gpt-hidden" not in ids


@pytest.mark.asyncio
async def test_v1_models_lists_unsupported_codex_shell_model_only_when_allowlisted(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-5.3-codex-spark", supported_in_api=False),
        _make_upstream_model(
            "gpt-internal",
            supported_in_api=False,
            raw={"shell_type": "internal", "visibility": "list"},
        ),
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
    allowlisted = await async_client.post(
        "/api/api-keys/",
        json={"name": "spark-opt-in", "allowedModels": ["gpt-5.2", "gpt-5.3-codex-spark", "gpt-internal"]},
    )
    all_models = await async_client.post("/api/api-keys/", json={"name": "all-models"})
    assert allowlisted.status_code == 200
    assert all_models.status_code == 200
    allowlisted_headers = {"Authorization": f"Bearer {allowlisted.json()['key']}"}
    all_models_headers = {"Authorization": f"Bearer {all_models.json()['key']}"}

    opted_in = await async_client.get("/v1/models", headers=allowlisted_headers)
    assert opted_in.status_code == 200
    assert {item["id"] for item in opted_in.json()["data"]} == {"gpt-5.2", "gpt-5.3-codex-spark"}

    unrestricted = await async_client.get("/v1/models", headers=all_models_headers)
    assert unrestricted.status_code == 200
    unrestricted_ids = {item["id"] for item in unrestricted.json()["data"]}
    assert "gpt-5.2" in unrestricted_ids
    assert "gpt-5.3-codex-spark" not in unrestricted_ids
    assert "gpt-internal" not in unrestricted_ids

    for path in ("/backend-api/codex/models", "/v1/models?client_version=0.1.0"):
        codex = await async_client.get(path, headers=allowlisted_headers)
        assert codex.status_code == 200
        payload = codex.json()
        assert {entry["slug"] for entry in payload["models"]} == {"gpt-5.2", "gpt-5.3-codex-spark"}
        assert {item["id"] for item in payload["data"]} == {"gpt-5.2", "gpt-5.3-codex-spark"}

        codex_unrestricted = await async_client.get(path, headers=all_models_headers)
        assert codex_unrestricted.status_code == 200
        unrestricted_payload = codex_unrestricted.json()
        assert "gpt-5.3-codex-spark" in {entry["slug"] for entry in unrestricted_payload["models"]}
        assert "gpt-5.3-codex-spark" not in {item["id"] for item in unrestricted_payload["data"]}


@pytest.mark.asyncio
async def test_v1_models_includes_supported_model_and_excludes_unsupported_spark_alias(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.3-codex", supported_in_api=False),
        _make_upstream_model("gpt-5.3-codex-spark", supported_in_api=True),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/v1/models")
    assert resp.status_code == 200
    ids = {item["id"] for item in resp.json()["data"]}
    assert "gpt-5.3-codex" not in ids
    assert "gpt-5.3-codex-spark" in ids


@pytest.mark.asyncio
async def test_v1_models_filters_openai_compatible_sources_by_api_key_assignment(async_client):
    first_source_id = await _create_model_source(async_client, name="vllm-first", model="vllm-visible")
    await _create_model_source(async_client, name="vllm-second", model="vllm-hidden")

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

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "source-scoped-key",
            "assignedSourceIds": [first_source_id],
        },
    )
    assert created.status_code == 200
    assert created.json()["sourceAssignmentScopeEnabled"] is True
    assert created.json()["assignedSourceIds"] == [first_source_id]

    response = await async_client.get(
        "/v1/models",
        headers={"Authorization": f"Bearer {created.json()['key']}"},
    )
    assert response.status_code == 200
    ids = {item["id"] for item in response.json()["data"]}

    assert "vllm-visible" in ids
    assert "vllm-hidden" not in ids

    deleted = await async_client.delete(f"/api/model-sources/{first_source_id}")
    assert deleted.status_code == 204

    listed_keys = await async_client.get("/api/api-keys/")
    assert listed_keys.status_code == 200
    listed_key = next(row for row in listed_keys.json() if row["id"] == created.json()["id"])
    assert listed_key["sourceAssignmentScopeEnabled"] is True
    assert listed_key["assignedSourceIds"] == []

    after_delete = await async_client.get(
        "/v1/models",
        headers={"Authorization": f"Bearer {created.json()['key']}"},
    )
    assert after_delete.status_code == 200
    ids_after_delete = {item["id"] for item in after_delete.json()["data"]}
    assert "vllm-hidden" not in ids_after_delete


@pytest.mark.asyncio
async def test_v1_models_filters_source_models_by_exact_allowlist(async_client):
    await _create_model_source(async_client, name="alias-source", model="gpt-5-high")
    await _create_model_source(async_client, name="plain-source", model="plain-source-model")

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

    alias_key = await async_client.post(
        "/api/api-keys/",
        json={"name": "exact source alias key", "allowedModels": ["gpt-5-high"]},
    )
    assert alias_key.status_code == 200
    alias_response = await async_client.get(
        "/v1/models",
        headers={"Authorization": f"Bearer {alias_key.json()['key']}"},
    )
    assert alias_response.status_code == 200
    alias_ids = {item["id"] for item in alias_response.json()["data"]}
    assert "gpt-5-high" in alias_ids
    assert "plain-source-model" not in alias_ids

    canonical_key = await async_client.post(
        "/api/api-keys/",
        json={"name": "canonical source alias key", "allowedModels": ["gpt-5"]},
    )
    assert canonical_key.status_code == 200
    canonical_response = await async_client.get(
        "/v1/models",
        headers={"Authorization": f"Bearer {canonical_key.json()['key']}"},
    )
    assert canonical_response.status_code == 200
    canonical_ids = {item["id"] for item in canonical_response.json()["data"]}
    assert "gpt-5-high" not in canonical_ids


@pytest.mark.asyncio
async def test_backend_codex_models_filters_source_models_by_exact_allowlist(async_client):
    await _create_model_source(
        async_client,
        name="codex-alias-source",
        model="gpt-5-high",
        supports_responses=True,
    )
    await _create_model_source(
        async_client,
        name="codex-plain-source",
        model="plain-source-model",
        supports_responses=True,
    )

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

    alias_key = await async_client.post(
        "/api/api-keys/",
        json={"name": "codex exact source alias key", "allowedModels": ["gpt-5-high"]},
    )
    assert alias_key.status_code == 200
    alias_response = await async_client.get(
        "/backend-api/codex/models",
        headers={"Authorization": f"Bearer {alias_key.json()['key']}"},
    )
    assert alias_response.status_code == 200
    alias_slugs = {item["slug"] for item in alias_response.json()["models"]}
    alias_data_ids = {item["id"] for item in alias_response.json()["data"]}
    assert "gpt-5-high" in alias_slugs
    assert "gpt-5-high" in alias_data_ids
    assert "plain-source-model" not in alias_slugs
    assert "plain-source-model" not in alias_data_ids

    canonical_key = await async_client.post(
        "/api/api-keys/",
        json={"name": "codex canonical source alias key", "allowedModels": ["gpt-5"]},
    )
    assert canonical_key.status_code == 200
    canonical_response = await async_client.get(
        "/backend-api/codex/models",
        headers={"Authorization": f"Bearer {canonical_key.json()['key']}"},
    )
    assert canonical_response.status_code == 200
    canonical_slugs = {item["slug"] for item in canonical_response.json()["models"]}
    canonical_data_ids = {item["id"] for item in canonical_response.json()["data"]}
    assert "gpt-5-high" not in canonical_slugs
    assert "gpt-5-high" not in canonical_data_ids


@pytest.mark.asyncio
async def test_backend_codex_models_includes_only_responses_capable_source_models(async_client):
    await _create_model_source(
        async_client,
        name="codex-source-responses",
        model="external-responses-model",
        supports_responses=True,
    )
    await _create_model_source(
        async_client,
        name="codex-source-chat",
        model="external-chat-only-model",
        supports_responses=False,
    )
    await _create_model_source(
        async_client,
        name="codex-source-non-streaming",
        model="external-non-streaming-responses-model",
        supports_responses=True,
        supports_streaming=False,
    )

    response = await async_client.get("/backend-api/codex/models")
    assert response.status_code == 200
    payload = response.json()
    slugs = {item["slug"] for item in payload["models"]}
    data_ids = {item["id"] for item in payload["data"]}

    assert "external-responses-model" in slugs
    assert "external-responses-model" in data_ids
    assert "external-chat-only-model" not in slugs
    assert "external-chat-only-model" not in data_ids
    assert "external-non-streaming-responses-model" not in slugs
    assert "external-non-streaming-responses-model" not in data_ids

    source_entry = next(item for item in payload["models"] if item["slug"] == "external-responses-model")
    assert "source_id" not in source_entry
    assert "source_kind" not in source_entry


@pytest.mark.asyncio
async def test_backend_codex_models_defaults_source_model_context_window(async_client):
    await _create_model_source(
        async_client,
        name="codex-source-default-context",
        model="external-default-context-model",
        supports_responses=True,
        context_window=None,
    )

    response = await async_client.get("/backend-api/codex/models")

    assert response.status_code == 200
    source_entry = next(item for item in response.json()["models"] if item["slug"] == "external-default-context-model")
    assert source_entry["context_window"] == 128_000
    assert source_entry["shell_type"] == "shell_command"
    assert source_entry["max_context_window"] == 128_000
    assert source_entry["truncation_policy"] == {"mode": "tokens", "limit": 10_000}
    assert source_entry["include_skills_usage_instructions"] is False
    assert source_entry["supports_image_detail_original"] is False
    assert source_entry["supports_search_tool"] is False
    assert source_entry["use_responses_lite"] is False
    assert source_entry["experimental_supported_tools"] == []
    assert source_entry["prefer_websockets"] is False


@pytest.mark.parametrize(
    "path",
    [
        "/backend-api/codex/models",
        "/v1/models?client_version=0.156.1",
    ],
)
@pytest.mark.parametrize(
    ("instructions_metadata", "expected"),
    [
        pytest.param(
            {"base_instructions": "Follow the source coding policy.\n  Keep 日本語 comments.\n"},
            "Follow the source coding policy.\n  Keep 日本語 comments.\n",
            id="string",
        ),
        pytest.param({"base_instructions": ""}, "", id="empty"),
        pytest.param({}, "", id="missing"),
        pytest.param({"base_instructions": None}, "", id="null"),
        pytest.param({"base_instructions": {"text": "instructions"}}, "", id="non-string"),
    ],
)
@pytest.mark.asyncio
async def test_codex_catalog_preserves_source_base_instructions(
    async_client,
    path: str,
    instructions_metadata: dict[str, JsonValue],
    expected: str,
):
    model = "external-source-instructions"
    metadata: dict[str, JsonValue] = {
        "tool_mode": "code_mode_only",
        "multi_agent_version": "v2",
        "use_responses_lite": False,
        "experimental_supported_tools": ["custom"],
        **instructions_metadata,
    }
    await _create_model_source(
        async_client,
        name="codex-source-instructions",
        model=model,
        supports_responses=True,
        raw_metadata_json=json.dumps(metadata),
    )

    response = await async_client.get(path)

    assert response.status_code == 200
    entry = next(item for item in response.json()["models"] if item["slug"] == model)
    assert entry["base_instructions"] == expected
    for key in ("tool_mode", "multi_agent_version", "use_responses_lite", "experimental_supported_tools"):
        assert entry[key] == metadata[key]


@pytest.mark.parametrize(
    ("case", "raw_tools", "expected_tools"),
    [
        ("mixed", ["custom", 42, {"type": "bad"}], ["custom"]),
        ("non-list", "custom", []),
    ],
)
@pytest.mark.asyncio
async def test_codex_catalog_sanitizes_invalid_source_tool_metadata(
    async_client,
    case: str,
    raw_tools: JsonValue,
    expected_tools: list[str],
):
    model = f"external-{case}-tool-metadata"
    await _create_model_source(
        async_client,
        name=f"codex-source-{case}-tool-metadata",
        model=model,
        supports_responses=True,
        raw_metadata_json=json.dumps({"experimental_supported_tools": raw_tools}),
    )

    response = await async_client.get("/backend-api/codex/models")

    assert response.status_code == 200
    entry = next(item for item in response.json()["models"] if item["slug"] == model)
    assert entry["experimental_supported_tools"] == expected_tools

    alias_response = await async_client.get(
        "/v1/models",
        params={"client_version": "0.144.3"},
    )
    assert alias_response.status_code == 200
    alias_entry = next(item for item in alias_response.json()["models"] if item["slug"] == model)
    assert alias_entry["experimental_supported_tools"] == expected_tools


@pytest.mark.asyncio
async def test_codex_catalog_preserves_source_multi_agent_metadata(async_client):
    """Source multi-agent metadata is preserved in the Codex catalog."""
    model = "external-multi-agent-model"

    metadata = {
        "base_instructions": "Use the source's coding policy.",
        "tool_mode": "code_mode_only",
        "multi_agent_version": "v2",
        "multi_agent_reasoning_effort": "xhigh",
        "supports_experimental_context": False,
        "supports_reasoning_effort_updates": True,
        "use_responses_lite": True,
        "experimental_supported_tools": ["custom"],
    }

    await _create_model_source(
        async_client,
        name="codex-source-multi-agent-metadata",
        model=model,
        supports_responses=True,
        raw_metadata_json=json.dumps(metadata),
    )

    for path in ("/backend-api/codex/models", "/v1/models?client_version=0.156.1"):
        response = await async_client.get(path)

        assert response.status_code == 200

        entry = next(item for item in response.json()["models"] if item["slug"] == model)

        for key, value in metadata.items():
            assert entry[key] == value


@pytest.mark.parametrize(
    ("case", "raw_policy"),
    [
        ("null", None),
        ("non-object", "tokens"),
        ("missing-limit", {"mode": "tokens"}),
        ("invalid-mode", {"mode": "characters", "limit": 1_234}),
        ("string-limit", {"mode": "tokens", "limit": "4096"}),
        ("limit-overflow", {"mode": "tokens", "limit": 2**63}),
    ],
)
@pytest.mark.asyncio
async def test_codex_catalog_defaults_invalid_source_truncation_policy(
    async_client,
    case: str,
    raw_policy: JsonValue,
):
    model = f"external-{case}-truncation-policy"
    await _create_model_source(
        async_client,
        name=f"codex-source-{case}-truncation-policy",
        model=model,
        supports_responses=True,
        raw_metadata_json=json.dumps({"truncation_policy": raw_policy}),
    )

    response = await async_client.get("/backend-api/codex/models")

    assert response.status_code == 200
    entry = next(item for item in response.json()["models"] if item["slug"] == model)
    assert entry["truncation_policy"] == {"mode": "tokens", "limit": 10_000}

    alias_response = await async_client.get(
        "/v1/models",
        params={"client_version": "0.144.3"},
    )
    assert alias_response.status_code == 200
    alias_entry = next(item for item in alias_response.json()["models"] if item["slug"] == model)
    assert alias_entry["truncation_policy"] == {"mode": "tokens", "limit": 10_000}


@pytest.mark.asyncio
async def test_backend_codex_models_never_exposes_source_request_overrides(async_client):
    await _create_model_source(
        async_client,
        name="codex-source-overrides",
        model="external-overrides-model",
        supports_responses=True,
        raw_metadata_json=json.dumps(
            {
                "source_request_overrides": {"options": {"num_ctx": 32768}, "temperature": 0.2},
                "supports_search_tool": True,
            }
        ),
    )

    response = await async_client.get("/backend-api/codex/models")

    assert response.status_code == 200
    payload = response.json()
    source_entry = next(item for item in payload["models"] if item["slug"] == "external-overrides-model")
    assert "source_request_overrides" not in source_entry
    # Capability metadata still flows through to the client-visible entry.
    assert source_entry["supports_search_tool"] is True
    # The operator override config must not leak anywhere in the catalog payload.
    assert "source_request_overrides" not in response.text


@pytest.mark.asyncio
async def test_backend_codex_models_returns_format1(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.3-codex",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
                "availability_nux": None,
                "upgrade": {"model": "gpt-5.4", "migration_markdown": "Upgrade!"},
            },
        ),
        _make_upstream_model(
            "gpt-5.2",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
            },
        ),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    payload = resp.json()
    assert "models" in payload
    assert isinstance(payload["models"], list)
    slugs = {m["slug"] for m in payload["models"]}
    assert {"gpt-5.2", "gpt-5.3-codex"}.issubset(slugs)
    assert payload["object"] == "list"
    data_ids = {m["id"] for m in payload["data"]}
    assert {"gpt-5.2", "gpt-5.3-codex"}.issubset(data_ids)


@pytest.mark.asyncio
async def test_backend_codex_models_unions_service_tiers_across_accounts(async_client):
    # Issue #1100: one account/plan without Fast entitlement must not strip Fast
    # from the shared /backend-api/codex/models catalog.
    registry = get_model_registry()
    fast = _make_upstream_model(
        "gpt-5.5",
        raw={
            "shell_type": "shell_command",
            "visibility": "list",
            "service_tiers": [{"slug": "default"}, {"slug": "fast"}],
            "additional_speed_tiers": ["fast"],
        },
    )
    no_fast = _make_upstream_model(
        "gpt-5.5",
        raw={
            "shell_type": "shell_command",
            "visibility": "list",
            "service_tiers": [{"slug": "default"}],
            "additional_speed_tiers": [],
        },
    )
    # no-Fast plan iterated last; last-writer-wins would drop Fast from the catalog.
    await registry.update({"pro": [fast], "plus": [no_fast]})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    model = next(m for m in resp.json()["models"] if m["slug"] == "gpt-5.5")
    tier_slugs = {t.get("slug") for t in (model.get("service_tiers") or [])}
    assert "fast" in tier_slugs
    assert "fast" in (model.get("additional_speed_tiers") or [])


@pytest.mark.asyncio
async def test_backend_codex_models_filters_unknown_reasoning_efforts(async_client):
    registry = get_model_registry()
    model = replace(
        _make_upstream_model(
            "source-gpt",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
            },
        ),
        supported_reasoning_levels=tuple(
            ReasoningLevel(effort=effort, description=effort)
            for effort in ("none", "high", "provider-specific", "ultra", "persistent")
        ),
        default_reasoning_level="provider-specific",
    )
    await registry.update({"plus": [model], "pro": [model]})

    resp = await async_client.get("/backend-api/codex/models")

    assert resp.status_code == 200
    entry = next(m for m in resp.json()["models"] if m["slug"] == "source-gpt")
    assert [level["effort"] for level in entry["supported_reasoning_levels"]] == [
        "none",
        "high",
        "ultra",
        "persistent",
    ]
    assert entry["default_reasoning_level"] is None


@pytest.mark.asyncio
async def test_backend_codex_models_does_not_reunion_stale_global_service_tiers(async_client):
    registry = get_model_registry()
    fast = _make_upstream_model(
        "gpt-5.5",
        raw={
            "shell_type": "shell_command",
            "visibility": "list",
            "service_tiers": [{"slug": "default"}, {"slug": "fast"}],
            "additional_speed_tiers": ["fast"],
        },
    )
    no_fast = _make_upstream_model(
        "gpt-5.5",
        raw={
            "shell_type": "shell_command",
            "visibility": "list",
            "service_tiers": [{"slug": "default"}],
            "additional_speed_tiers": [],
        },
    )

    await registry.update({"pro": [fast], "plus": [no_fast]})
    await registry.update({"plus": [no_fast]})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    model = next(m for m in resp.json()["models"] if m["slug"] == "gpt-5.5")
    tier_slugs = {t.get("slug") for t in (model.get("service_tiers") or [])}
    assert "fast" not in tier_slugs
    assert "fast" not in (model.get("additional_speed_tiers") or [])


@pytest.mark.asyncio
async def test_backend_codex_models_data_keeps_only_list_visible_models(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-visible",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
            },
        ),
        _make_upstream_model(
            "gpt-hidden",
            raw={
                "shell_type": "shell_command",
                "visibility": "hide",
            },
        ),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    payload = resp.json()
    assert {"gpt-visible", "gpt-hidden"}.issubset({m["slug"] for m in payload["models"]})
    data = {m["id"]: m for m in payload["data"]}
    assert "gpt-visible" in data
    assert "gpt-hidden" not in data
    assert data["gpt-visible"]["object"] == "model"
    assert data["gpt-visible"]["owned_by"] == "codex-lb"


@pytest.mark.asyncio
async def test_backend_codex_models_lists_codex_shell_models_not_supported_in_v1(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.3-codex-spark",
            supported_in_api=False,
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
            },
        ),
    ]
    await registry.update({"pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    payload = resp.json()
    entries = {m["slug"]: m for m in payload["models"]}

    assert entries["gpt-5.3-codex-spark"]["supported_in_api"] is False
    assert entries["gpt-5.3-codex-spark"]["visibility"] == "list"
    assert "gpt-5.3-codex-spark" not in {m["id"] for m in payload["data"]}


@pytest.mark.asyncio
async def test_backend_codex_models_excludes_unsupported_non_shell_models(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-internal",
            supported_in_api=False,
            raw={
                "shell_type": "internal",
                "visibility": "list",
            },
        ),
    ]
    await registry.update({"pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    payload = resp.json()
    assert "gpt-internal" not in {m["slug"] for m in payload["models"]}
    assert "gpt-internal" not in {m["id"] for m in payload["data"]}


@pytest.mark.asyncio
async def test_backend_codex_models_entry_has_upstream_fields(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.3-codex",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
                "availability_nux": None,
                "upgrade": {"model": "gpt-5.4", "migration_markdown": "Upgrade!"},
                "model_messages": {
                    "instructions_template": "You are a coding assistant.",
                    "instructions_variables": {"personality_default": ""},
                    "approvals": None,
                },
            },
            base_instructions="You are a helpful coding assistant.",
        ),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    entries = resp.json()["models"]
    entry = next(m for m in entries if m["slug"] == "gpt-5.3-codex")

    assert entry["display_name"] == "gpt-5.3-codex"
    assert entry["description"] == "Test model gpt-5.3-codex"
    assert entry["base_instructions"] == "You are a helpful coding assistant."
    assert entry["context_window"] == 272000
    assert entry["supported_in_api"] is True
    assert entry["shell_type"] == "shell_command"
    assert entry["visibility"] == "list"
    assert entry["availability_nux"] is None
    assert entry["upgrade"] == {"model": "gpt-5.4", "migration_markdown": "Upgrade!"}
    assert entry["model_messages"] == {
        "instructions_template": "You are a coding assistant.",
        "instructions_variables": {"personality_default": ""},
        "approvals": None,
    }


@pytest.mark.asyncio
async def test_backend_codex_models_preserves_upstream_visibility(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.3-codex",
            raw={
                "shell_type": "shell_command",
                "visibility": "hide",
            },
        ),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    entries = resp.json()["models"]
    entry = next(m for m in entries if m["slug"] == "gpt-5.3-codex")
    assert entry["visibility"] == "hide"


@pytest.mark.asyncio
async def test_backend_codex_models_filters_disallowed_models(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2", base_instructions="allowed"),
        _make_upstream_model("gpt-5.3-codex", base_instructions="blocked"),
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
            "name": "codex-restricted",
            "allowedModels": ["gpt-5.2"],
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]

    resp = await async_client.get("/backend-api/codex/models", headers={"Authorization": f"Bearer {key}"})
    assert resp.status_code == 200
    entries = resp.json()["models"]
    assert [entry["slug"] for entry in entries] == ["gpt-5.2"]
    assert entries[0]["base_instructions"] == "allowed"


@pytest.mark.asyncio
async def test_backend_codex_models_rewrites_visibility_when_opted_in(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.2",
            raw={
                "shell_type": "shell_command",
                "visibility": "hide",
            },
        ),
        _make_upstream_model(
            "gpt-5.3-codex",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
            },
        ),
        _make_upstream_model(
            "gpt-hidden",
            supported_in_api=False,
            raw={
                "shell_type": "internal",
                "visibility": "list",
            },
        ),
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
            "name": "codex-visibility",
            "allowedModels": ["gpt-5.2", "gpt-hidden"],
            "applyToCodexModel": True,
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]

    resp = await async_client.get("/backend-api/codex/models", headers={"Authorization": f"Bearer {key}"})
    assert resp.status_code == 200

    entries = {entry["slug"]: entry for entry in resp.json()["models"]}
    assert {"gpt-5.2", "gpt-5.3-codex"}.issubset(entries)
    assert "gpt-hidden" not in entries
    assert entries["gpt-5.2"]["visibility"] == "list"
    assert entries["gpt-5.3-codex"]["visibility"] == "hide"


@pytest.mark.asyncio
async def test_backend_codex_models_visibility_allowlist_respects_enforced_model(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.2",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
            },
        ),
        _make_upstream_model(
            "gpt-5.3-codex",
            raw={
                "shell_type": "shell_command",
                "visibility": "hide",
            },
        ),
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
            "name": "codex-visibility-enforced",
            "allowedModels": ["gpt-5.2", "gpt-5.3-codex"],
            "applyToCodexModel": True,
            "enforcedModel": "gpt-5.3-codex",
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]

    resp = await async_client.get("/backend-api/codex/models", headers={"Authorization": f"Bearer {key}"})
    assert resp.status_code == 200

    entries = {entry["slug"]: entry for entry in resp.json()["models"]}
    assert {"gpt-5.2", "gpt-5.3-codex"}.issubset(entries)
    assert entries["gpt-5.2"]["visibility"] == "hide"
    assert entries["gpt-5.3-codex"]["visibility"] == "list"


@pytest.mark.asyncio
async def test_model_catalogs_canonicalize_enforced_model_alias(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.2",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
            },
        ),
        _make_upstream_model(
            "gpt-5.4-mini",
            raw={
                "shell_type": "shell_command",
                "visibility": "hide",
            },
        ),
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
            "name": "catalog-enforced-alias",
            "allowedModels": ["gpt-5.4-mini-high"],
            "applyToCodexModel": True,
            "enforcedModel": "gpt-5.4-mini-high",
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]

    v1_resp = await async_client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert v1_resp.status_code == 200
    assert [entry["id"] for entry in v1_resp.json()["data"]] == ["gpt-5.4-mini"]

    codex_resp = await async_client.get("/backend-api/codex/models", headers={"Authorization": f"Bearer {key}"})
    assert codex_resp.status_code == 200
    entries = {entry["slug"]: entry for entry in codex_resp.json()["models"]}
    assert {"gpt-5.2", "gpt-5.4-mini"}.issubset(entries)
    assert entries["gpt-5.2"]["visibility"] == "hide"
    assert entries["gpt-5.4-mini"]["visibility"] == "list"


@pytest.mark.asyncio
async def test_backend_codex_models_preserves_original_flow_without_allowlist(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.2",
            raw={
                "shell_type": "shell_command",
                "visibility": "hide",
            },
        ),
        _make_upstream_model(
            "gpt-5.3-codex",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
            },
        ),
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
            "name": "codex-visibility-no-allowlist",
            "applyToCodexModel": True,
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]

    resp = await async_client.get("/backend-api/codex/models", headers={"Authorization": f"Bearer {key}"})
    assert resp.status_code == 200

    entries = {entry["slug"]: entry for entry in resp.json()["models"]}
    assert {"gpt-5.2", "gpt-5.3-codex"}.issubset(entries)
    assert entries["gpt-5.2"]["visibility"] == "hide"
    assert entries["gpt-5.3-codex"]["visibility"] == "list"


@pytest.mark.asyncio
async def test_backend_codex_models_keeps_supported_in_api_false_entries_out_of_data(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-5.3-codex"),
        _make_upstream_model(
            "gpt-5.3-codex-spark",
            supported_in_api=False,
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
            },
        ),
    ]
    await registry.update({"plus": models, "pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    slugs = {m["slug"] for m in resp.json()["models"]}
    assert "gpt-5.2" in slugs
    assert "gpt-5.3-codex" in slugs
    assert "gpt-5.3-codex-spark" in slugs
    assert "gpt-5.3-codex-spark" not in {m["id"] for m in resp.json()["data"]}


@pytest.mark.asyncio
async def test_backend_codex_models_uses_bootstrap_models_when_registry_not_populated(async_client):
    registry = get_model_registry()
    registry._snapshot = None
    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    payload = resp.json()
    slugs = {item["slug"] for item in payload["models"]}
    assert slugs == BOOTSTRAP_MODEL_SLUGS
    data_ids = {item["id"] for item in payload["data"]}
    assert data_ids.issubset(BOOTSTRAP_MODEL_SLUGS)
    assert data_ids
    assert "gpt-5.5-pro" not in slugs
    assert all(not slug.startswith("gpt-image-") for slug in slugs)


@pytest.mark.asyncio
async def test_model_sets_are_consistent_across_api_endpoints(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-5.3-codex"),
        _make_upstream_model(
            "gpt-hidden",
            supported_in_api=False,
            raw={
                "shell_type": "internal",
                "visibility": "list",
            },
        ),
        _make_upstream_model("gpt-shell-only", supported_in_api=False),
    ]
    await registry.update({"plus": models, "pro": models})

    dashboard = await async_client.get("/api/models")
    v1 = await async_client.get("/v1/models")
    codex = await async_client.get("/backend-api/codex/models")

    assert dashboard.status_code == 200
    assert v1.status_code == 200
    assert codex.status_code == 200

    dashboard_ids = {item["id"] for item in dashboard.json()["models"] if not item.get("apiUnsupported")}
    v1_ids = {item["id"] for item in v1.json()["data"]}
    codex_slugs = {item["slug"] for item in codex.json()["models"]}
    codex_data_ids = {item["id"] for item in codex.json()["data"]}
    assert "gpt-hidden" not in dashboard_ids
    assert "gpt-hidden" not in v1_ids
    assert "gpt-hidden" not in codex_slugs
    assert "gpt-shell-only" not in v1_ids
    assert dashboard_ids == v1_ids == codex_data_ids
    assert dashboard_ids.issubset(codex_slugs)


@pytest.mark.asyncio
async def test_dashboard_models_exposes_extended_reasoning_efforts(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.6-sol",
            raw={
                "shell_type": "shell_command",
                "visibility": "list",
            },
        )
    ]
    models[0] = replace(
        models[0],
        supported_reasoning_levels=tuple(
            ReasoningLevel(effort=effort, description=effort)
            for effort in ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
        ),
        default_reasoning_level="persistent",
    )
    await registry.update({"plus": models, "pro": models})

    response = await async_client.get("/api/models")

    assert response.status_code == 200
    model = next(item for item in response.json()["models"] if item["id"] == "gpt-5.6-sol")
    assert model["supportedReasoningEfforts"] == [
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
        "persistent",
    ]
    assert model["defaultReasoningEffort"] == "persistent"


@pytest.mark.asyncio
async def test_dashboard_models_flags_unsupported_codex_shell_models(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-5.3-codex-spark", supported_in_api=False),
        _make_upstream_model(
            "gpt-internal",
            supported_in_api=False,
            raw={"shell_type": "internal", "visibility": "list"},
        ),
    ]
    await registry.update({"plus": models, "pro": models})

    response = await async_client.get("/api/models")

    assert response.status_code == 200
    entries = {item["id"]: item for item in response.json()["models"]}
    assert entries["gpt-5.2"]["apiUnsupported"] is False
    assert entries["gpt-5.3-codex-spark"]["apiUnsupported"] is True
    assert "gpt-internal" not in entries


async def _put_context_window_override(async_client, slug: str, context_window: int) -> None:
    # M4 model catalogue: the override is a dashboard row, not a settings
    # monkeypatch, so the catalog is exercised through the same cached snapshot
    # production reads.
    response = await async_client.put(
        f"/api/settings/model-context-window-overrides/{slug}", json={"contextWindow": context_window}
    )
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_model_context_window_override(async_client):
    registry = get_model_registry()
    models = [_make_upstream_model("gpt-5.4")]
    await registry.update({"pro": models})

    await _put_context_window_override(async_client, "gpt-5.4", 515000)

    # /backend-api/codex/models
    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    entry = next(m for m in resp.json()["models"] if m["slug"] == "gpt-5.4")
    assert entry["context_window"] == 515000

    # /v1/models
    resp_v1 = await async_client.get("/v1/models")
    assert resp_v1.status_code == 200
    v1_entry = next(m for m in resp_v1.json()["data"] if m["id"] == "gpt-5.4")
    metadata = v1_entry["metadata"]
    assert metadata["context_window"] == 515000
    # An explicit operator override is the reported input budget too: generic
    # OpenAI-compatible clients read `context_length`/`contextLength` and would
    # otherwise cap themselves at the un-overridden upstream window.
    assert metadata["input_context_window"] == 515000
    assert v1_entry["capabilities"]["context_length"] == 515000
    assert v1_entry["contextLength"] == 515000
    assert v1_entry["context_length"] == 515000


@pytest.mark.asyncio
async def test_model_context_window_override_clamped_to_max_context_window(async_client):
    registry = get_model_registry()
    models = [_make_upstream_model("gpt-5.4", raw=_raw_with_max_context_window(872_000))]
    await registry.update({"pro": models})

    await _put_context_window_override(async_client, "gpt-5.4", 1_000_000)

    resp_v1 = await async_client.get("/v1/models")
    assert resp_v1.status_code == 200
    v1_entry = next(m for m in resp_v1.json()["data"] if m["id"] == "gpt-5.4")

    # The reported input budget never exceeds the upstream-declared ceiling, and
    # `metadata.context_window` reports the same clamped value: the override is
    # resolved once, so the clamp cannot reintroduce a dual-budget split.
    assert v1_entry["metadata"]["context_window"] == 872_000
    assert v1_entry["metadata"]["input_context_window"] == 872_000
    assert v1_entry["capabilities"]["context_length"] == 872_000
    assert v1_entry["contextLength"] == 872_000
    assert v1_entry["context_length"] == 872_000

    # The Codex-native catalog shares the same single resolution.
    resp_codex = await async_client.get("/backend-api/codex/models")
    assert resp_codex.status_code == 200
    native_entry = next(m for m in resp_codex.json()["models"] if m["slug"] == "gpt-5.4")
    assert native_entry["context_window"] == 872_000
    assert native_entry["max_context_window"] == 872_000


@pytest.mark.asyncio
async def test_model_context_window_override_applies_to_codex_models_data_alias(async_client):
    registry = get_model_registry()
    models = [_make_upstream_model("gpt-5.4")]
    await registry.update({"pro": models})

    await _put_context_window_override(async_client, "gpt-5.4", 515_000)

    # The OpenAI-compatible `data` alias on /backend-api/codex/models is built
    # from the same list-item shape as /v1/models, so the override reaches its
    # context_length-family fields too (pinned: both views advertise one budget).
    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    payload = resp.json()
    native_entry = next(m for m in payload["models"] if m["slug"] == "gpt-5.4")
    assert native_entry["context_window"] == 515_000
    alias_item = next(m for m in payload["data"] if m["id"] == "gpt-5.4")
    assert alias_item["metadata"]["context_window"] == 515_000
    assert alias_item["metadata"]["input_context_window"] == 515_000
    assert alias_item["capabilities"]["context_length"] == 515_000
    assert alias_item["contextLength"] == 515_000
    assert alias_item["context_length"] == 515_000


@pytest.mark.asyncio
async def test_dashboard_context_window_override_wins_over_environment_without_restart(async_client, monkeypatch):
    """A dashboard row beats the CODEX_LB_MODEL_CONTEXT_WINDOW_OVERRIDES entry for
    its slug on the next catalog request, and deleting the row falls back to the
    environment entry — no restart, no settings reload."""
    registry = get_model_registry()
    await registry.update({"pro": [_make_upstream_model("gpt-5.4"), _make_upstream_model("gpt-5.5")]})

    from app.core.config.settings import get_settings
    from app.modules.proxy import api as proxy_api_module

    environment = get_settings().model_copy(update={"model_context_window_overrides": {"gpt-5.4": 300_000}})
    monkeypatch.setattr(proxy_api_module, "get_settings", lambda: environment)

    async def _native_windows() -> dict[str, int]:
        resp = await async_client.get("/backend-api/codex/models")
        assert resp.status_code == 200
        return {m["slug"]: m["context_window"] for m in resp.json()["models"] if m["slug"] in {"gpt-5.4", "gpt-5.5"}}

    # No dashboard row: the environment entry is the per-slug fallback.
    assert await _native_windows() == {"gpt-5.4": 300_000, "gpt-5.5": 272_000}

    await _put_context_window_override(async_client, "gpt-5.4", 515_000)
    assert await _native_windows() == {"gpt-5.4": 515_000, "gpt-5.5": 272_000}

    # Another slug's row does not disturb the environment-inherited one.
    await _put_context_window_override(async_client, "gpt-5.5", 400_000)
    deleted = await async_client.delete("/api/settings/model-context-window-overrides/gpt-5.4")
    assert deleted.status_code == 200
    assert await _native_windows() == {"gpt-5.4": 300_000, "gpt-5.5": 400_000}


@pytest.mark.asyncio
async def test_catalog_serves_the_last_known_overrides_when_the_row_read_fails(async_client, monkeypatch):
    """An invalidation expires the snapshot's freshness but keeps the rows, so a
    catalog request during a database blip serves the last known window instead
    of failing the request."""
    registry = get_model_registry()
    await registry.update({"pro": [_make_upstream_model("gpt-5.4")]})
    await _put_context_window_override(async_client, "gpt-5.4", 515_000)

    async def _native_window() -> int:
        resp = await async_client.get("/backend-api/codex/models")
        assert resp.status_code == 200
        return next(model["context_window"] for model in resp.json()["models"] if model["slug"] == "gpt-5.4")

    assert await _native_window() == 515_000

    from app.core.config.context_window_overrides import get_model_context_window_overrides_cache
    from app.modules.settings import repository as settings_repository_module

    # Warm snapshot, then an unrelated settings bump plus an unreachable
    # database: the catalog must still answer with the stored override.
    await get_model_context_window_overrides_cache().invalidate(propagate=False)

    class _UnreachableRepository:
        def __init__(self, session) -> None:
            self._session = session

        async def by_slug(self) -> dict[str, int]:
            raise RuntimeError("database unreachable")

    monkeypatch.setattr(settings_repository_module, "ModelContextWindowOverridesRepository", _UnreachableRepository)
    assert await _native_window() == 515_000


@pytest.mark.asyncio
async def test_model_context_window_no_override(async_client):
    registry = get_model_registry()
    models = [_make_upstream_model("gpt-5.4")]
    await registry.update({"pro": models})

    resp = await async_client.get("/backend-api/codex/models")
    assert resp.status_code == 200
    entry = next(m for m in resp.json()["models"] if m["slug"] == "gpt-5.4")
    assert entry["context_window"] == 272000


def _raw_with_max_context_window(max_context_window: int) -> dict[str, JsonValue]:
    return {
        "shell_type": "shell_command",
        "visibility": "list",
        "max_context_window": max_context_window,
        "auto_compact_token_limit": None,
    }


@pytest.mark.asyncio
async def test_v1_models_reports_backend_context_window(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-6-astra", raw=_raw_with_max_context_window(872_000)),
        _make_upstream_model("gpt-6-sol", raw=_raw_with_max_context_window(872_000)),
        _make_upstream_model("gpt-6-luna", raw=_raw_with_max_context_window(872_000)),
        _make_upstream_model("gpt-5.4", raw=_raw_with_max_context_window(1_000_000)),
        _make_upstream_model("gpt-5.5", raw=_raw_with_max_context_window(272_000)),
        _make_upstream_model("gpt-5.4-mini", raw=_raw_with_max_context_window(272_000)),
        _make_upstream_model("gpt-5.3-codex", raw=_raw_with_max_context_window(272_000)),
    ]
    await registry.update({"pro": models})

    resp_v1 = await async_client.get("/v1/models")
    assert resp_v1.status_code == 200
    metadata_by_id = {item["id"]: item["metadata"] for item in resp_v1.json()["data"]}

    for slug in (
        "gpt-6-astra",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-5.4",
        "gpt-5.5",
        "gpt-5.4-mini",
        "gpt-5.3-codex",
    ):
        metadata = metadata_by_id[slug]
        assert metadata["context_window"] == 272_000
        assert metadata["input_context_window"] == 272_000
        assert metadata["max_output_tokens"] == 128_000
        entry = next(item for item in resp_v1.json()["data"] if item["id"] == slug)
        assert entry["api_types"] == ["chat_completions"]
        assert entry["capabilities"]["context_length"] == 272_000
        assert entry["capabilities"]["max_output_tokens"] == 128_000
        assert entry["capabilities"]["supports_reasoning"] is True
        assert entry["capabilities"]["supportsImages"] is True
        assert entry["capabilities"]["supports_images"] is True
        assert entry["capabilities"]["supports_vision"] is True
        assert entry["capabilities"]["supports_tool_use"] is True
        assert entry["capabilities"]["supports_streaming"] is True
        assert entry["capabilities"]["output_modalities"] == ["text"]
        assert entry["contextLength"] == 272_000
        assert entry["context_length"] == 272_000
        assert entry["maxOutputTokens"] == 128_000
        assert entry["max_output_tokens"] == 128_000

    resp_codex = await async_client.get("/backend-api/codex/models")
    assert resp_codex.status_code == 200
    codex_by_slug = {item["slug"]: item for item in resp_codex.json()["models"]}
    assert codex_by_slug["gpt-5.4"]["context_window"] == 272_000
    assert codex_by_slug["gpt-5.4"]["max_context_window"] == 1_000_000
    assert codex_by_slug["gpt-5.5"]["context_window"] == 272_000
    assert codex_by_slug["gpt-5.5"]["max_context_window"] == 272_000


@pytest.mark.asyncio
async def test_v1_models_prefers_raw_max_output_tokens_over_slug_fallback(async_client):
    registry = get_model_registry()
    raw = _raw_with_max_context_window(872_000)
    raw["max_output_tokens"] = 96_000
    models = [_make_upstream_model("gpt-6-sol", raw=raw)]
    await registry.update({"pro": models})

    resp = await async_client.get("/v1/models")
    assert resp.status_code == 200
    entry = next(item for item in resp.json()["data"] if item["id"] == "gpt-6-sol")
    assert entry["metadata"]["max_output_tokens"] == 96_000
    assert entry["capabilities"]["max_output_tokens"] == 96_000
    assert entry["maxOutputTokens"] == 96_000
    assert entry["max_output_tokens"] == 96_000


@pytest.mark.asyncio
async def test_v1_models_exposes_speed_tier_metadata(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model(
            "gpt-5.5",
            raw={
                "additional_speed_tiers": ["fast"],
                "default_service_tier": "priority",
                "service_tiers": [
                    {
                        "id": "priority",
                        "name": "Fast",
                        "description": "1.5x speed, increased usage",
                    }
                ],
            },
        )
    ]
    await registry.update({"pro": models})

    resp = await async_client.get("/v1/models")
    assert resp.status_code == 200
    entry = next(item for item in resp.json()["data"] if item["id"] == "gpt-5.5")
    metadata = entry["metadata"]

    assert metadata["additional_speed_tiers"] == ["fast"]
    assert metadata["default_service_tier"] == "priority"
    assert metadata["service_tiers"] == [
        {
            "id": "priority",
            "name": "Fast",
            "description": "1.5x speed, increased usage",
        }
    ]


@pytest.mark.asyncio
async def test_v1_models_omits_speed_tier_metadata_when_upstream_omits_it(async_client):
    registry = get_model_registry()
    models = [_make_upstream_model("gpt-5.5")]
    await registry.update({"pro": models})

    resp = await async_client.get("/v1/models")
    assert resp.status_code == 200
    entry = next(item for item in resp.json()["data"] if item["id"] == "gpt-5.5")
    metadata = entry["metadata"]

    assert "additional_speed_tiers" not in metadata
    assert "default_service_tier" not in metadata
    assert "service_tiers" not in metadata


@pytest.mark.asyncio
async def test_v1_models_does_not_promote_raw_max_context_window(async_client):
    registry = get_model_registry()
    models = [_make_upstream_model("gpt-custom", raw=_raw_with_max_context_window(900_000))]
    await registry.update({"pro": models})

    resp = await async_client.get("/v1/models")
    assert resp.status_code == 200
    entry = next(item for item in resp.json()["data"] if item["id"] == "gpt-custom")

    assert entry["metadata"]["context_window"] == 272_000
    assert entry["metadata"]["input_context_window"] == 272_000
    assert entry["metadata"].get("max_output_tokens") is None


@pytest.mark.asyncio
async def test_codex_catalog_hides_last_known_metadata_omitted_by_live_refresh(async_client):
    registry = get_model_registry()
    sol = _make_upstream_model(
        "gpt-5.6-sol",
        base_instructions="full live sol instructions",
        raw={
            "shell_type": "shell_command",
            "visibility": "list",
            "use_responses_lite": True,
        },
    )
    terra = _make_upstream_model("gpt-5.6-terra")
    await registry.update({"plus": [sol, terra]})
    await registry.update({"plus": [terra]})

    codex_resp = await async_client.get(
        "/backend-api/codex/models",
        params={"client_version": "0.144.1"},
    )
    assert codex_resp.status_code == 200
    entries = {item["slug"]: item for item in codex_resp.json()["models"]}
    assert entries["gpt-5.6-sol"]["visibility"] == "hide"
    assert entries["gpt-5.6-sol"]["base_instructions"] == "full live sol instructions"
    assert entries["gpt-5.6-sol"]["use_responses_lite"] is True
    assert entries["gpt-5.6-terra"]["visibility"] == "list"

    v1_resp = await async_client.get("/v1/models")
    assert v1_resp.status_code == 200
    assert "gpt-5.6-sol" not in {item["id"] for item in v1_resp.json()["data"]}


@pytest.mark.asyncio
async def test_codex_catalog_completes_required_fields_for_hidden_bootstrap_metadata(async_client):
    registry = get_model_registry()
    live_sol = _make_upstream_model(
        "gpt-5.6-sol",
        raw={
            "shell_type": "shell_command",
            "visibility": "list",
            "truncation_policy": {"mode": "tokens", "limit": 4_096, "future_setting": "preserved"},
            "experimental_supported_tools": ["live-tool"],
        },
    )
    await registry.update({"pro": [live_sol]})
    registry_state = await registry.export_state()
    legacy_metadata = dict(registry_state.metadata_models or {})
    legacy_raw: dict[str, JsonValue] = {
        "shell_type": "shell_command",
        "visibility": "list",
        "availability_nux": None,
    }
    legacy_metadata["gpt-5.2"] = _make_upstream_model("gpt-5.2", raw=legacy_raw)
    legacy_metadata["gpt-5.3-codex"] = _make_upstream_model("gpt-5.3-codex", raw=legacy_raw)
    await registry.import_state(
        ModelRegistryExport(snapshot=registry_state.snapshot, metadata_models=legacy_metadata),
        content_hash="legacy-metadata-without-required-fields",
    )

    response = await async_client.get(
        "/backend-api/codex/models",
        params={"client_version": "0.144.3"},
    )

    assert response.status_code == 200
    entries = {entry["slug"]: entry for entry in response.json()["models"]}
    assert entries["gpt-5.2"]["visibility"] == "hide"
    assert entries["gpt-5.2"]["truncation_policy"] == {"mode": "bytes", "limit": 10_000}
    assert entries["gpt-5.2"]["experimental_supported_tools"] == []
    assert entries["gpt-5.3-codex"]["visibility"] == "hide"
    assert entries["gpt-5.3-codex"]["truncation_policy"] == {"mode": "tokens", "limit": 10_000}
    assert entries["gpt-5.3-codex"]["experimental_supported_tools"] == []
    assert entries["gpt-5.6-sol"]["truncation_policy"] == {
        "mode": "tokens",
        "limit": 4_096,
        "future_setting": "preserved",
    }
    assert entries["gpt-5.6-sol"]["experimental_supported_tools"] == ["live-tool"]

    alias_response = await async_client.get(
        "/v1/models",
        params={"client_version": "0.144.3"},
    )
    assert alias_response.status_code == 200
    assert alias_response.json() == response.json()


@pytest.mark.asyncio
async def test_source_model_shadows_retained_metadata_with_the_same_slug(async_client):
    registry = get_model_registry()
    sol = _make_upstream_model("gpt-5.6-sol", base_instructions="retained subscription metadata")
    terra = _make_upstream_model("gpt-5.6-terra")
    await registry.update({"plus": [sol, terra]})
    await registry.update({"plus": [terra]})
    await _create_model_source(
        async_client,
        name="live-sol-source",
        model="gpt-5.6-sol",
        supports_responses=True,
    )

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
    created = await async_client.post(
        "/api/api-keys/",
        json={"name": "exact live sol source", "allowedModels": ["gpt-5.6-sol"]},
    )
    assert created.status_code == 200

    response = await async_client.get(
        "/backend-api/codex/models",
        headers={"Authorization": f"Bearer {created.json()['key']}"},
    )
    assert response.status_code == 200
    entries = [item for item in response.json()["models"] if item["slug"] == "gpt-5.6-sol"]
    assert len(entries) == 1
    assert entries[0]["visibility"] == "list"
    assert "gpt-5.6-sol" in {item["id"] for item in response.json()["data"]}


@pytest.mark.asyncio
async def test_filtered_same_slug_source_does_not_hide_allowed_retained_metadata(async_client):
    registry = get_model_registry()
    sol = _make_upstream_model("gpt-5.6-sol", base_instructions="retained subscription metadata")
    terra = _make_upstream_model("gpt-5.6-terra")
    await registry.update({"plus": [sol, terra]})
    await registry.update({"plus": [terra]})
    await _create_model_source(
        async_client,
        name="filtered-live-sol-source",
        model="gpt-5.6-sol",
        supports_responses=True,
    )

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
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "canonical retained sol alias",
            "allowedModels": ["gpt-5.6-sol-extra-high-fast"],
        },
    )
    assert created.status_code == 200

    response = await async_client.get(
        "/backend-api/codex/models",
        headers={"Authorization": f"Bearer {created.json()['key']}"},
    )
    assert response.status_code == 200
    entries = [item for item in response.json()["models"] if item["slug"] == "gpt-5.6-sol"]
    assert len(entries) == 1
    assert entries[0]["visibility"] == "hide"
    assert entries[0]["base_instructions"] == "retained subscription metadata"
    assert "gpt-5.6-sol" not in {item["id"] for item in response.json()["data"]}


@pytest.mark.asyncio
async def test_raw_hidden_same_slug_source_does_not_shadow_retained_metadata(async_client):
    registry = get_model_registry()
    sol = _make_upstream_model(
        "gpt-5.6-sol",
        base_instructions="retained sol metadata",
        raw={"use_responses_lite": True},
    )
    terra = _make_upstream_model("gpt-5.6-terra")
    await registry.update({"plus": [sol, terra]})
    await registry.update({"plus": [terra]})
    await _create_model_source(
        async_client,
        name="raw-hidden-same-slug-sol-source",
        model="gpt-5.6-sol",
        supports_responses=True,
        raw_metadata_json=json.dumps({"visibility": "hide", "use_responses_lite": False}),
    )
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
            "name": "raw-hidden-source-codex-visibility",
            "allowedModels": ["gpt-5.6-sol"],
            "applyToCodexModel": True,
        },
    )
    assert created.status_code == 200

    response = await async_client.get(
        "/backend-api/codex/models",
        headers={"Authorization": f"Bearer {created.json()['key']}"},
    )

    assert response.status_code == 200
    entries = {item["slug"]: item for item in response.json()["models"]}
    assert entries["gpt-5.6-sol"]["visibility"] == "hide"
    assert entries["gpt-5.6-sol"]["base_instructions"] == "retained sol metadata"
    assert entries["gpt-5.6-sol"]["use_responses_lite"] is True
    assert "gpt-5.6-sol" not in {item["id"] for item in response.json()["data"]}


@pytest.mark.asyncio
async def test_list_visible_same_slug_source_wins_over_earlier_hidden_source(async_client):
    registry = get_model_registry()
    sol = _make_upstream_model("gpt-5.6-sol", base_instructions="retained sol metadata")
    terra = _make_upstream_model("gpt-5.6-terra")
    await registry.update({"plus": [sol, terra]})
    await registry.update({"plus": [terra]})
    await _create_model_source(
        async_client,
        name="first-hidden-same-slug-source",
        model="gpt-5.6-sol",
        supports_responses=True,
        raw_metadata_json=json.dumps({"visibility": "hide", "use_responses_lite": False}),
    )
    await _create_model_source(
        async_client,
        name="second-visible-same-slug-source",
        model="gpt-5.6-sol",
        supports_responses=True,
        raw_metadata_json=json.dumps({"visibility": "list", "use_responses_lite": True}),
    )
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
            "name": "visible-source-precedence",
            "allowedModels": ["gpt-5.6-sol"],
            "applyToCodexModel": True,
        },
    )
    assert created.status_code == 200

    response = await async_client.get(
        "/backend-api/codex/models",
        headers={"Authorization": f"Bearer {created.json()['key']}"},
    )

    assert response.status_code == 200
    entries = [item for item in response.json()["models"] if item["slug"] == "gpt-5.6-sol"]
    assert len(entries) == 1
    assert entries[0]["visibility"] == "list"
    assert entries[0]["use_responses_lite"] is True
    assert "gpt-5.6-sol" in {item["id"] for item in response.json()["data"]}


@pytest.mark.asyncio
async def test_first_partial_refresh_serves_hidden_bootstrap_metadata(async_client):
    registry = get_model_registry()
    await registry.update({"plus": [_make_upstream_model("gpt-5.6-terra")]})

    codex_resp = await async_client.get("/backend-api/codex/models")
    entries = {item["slug"]: item for item in codex_resp.json()["models"]}
    assert entries["gpt-5.6-sol"]["visibility"] == "hide"
    assert entries["gpt-5.6-sol"]["use_responses_lite"] is True

    v1_resp = await async_client.get("/v1/models")
    assert "gpt-5.6-sol" not in {item["id"] for item in v1_resp.json()["data"]}


@pytest.mark.asyncio
async def test_codex_visibility_allowlist_keeps_retained_metadata_hidden(async_client):
    registry = get_model_registry()
    sol = _make_upstream_model("gpt-5.6-sol", base_instructions="retained sol")
    terra = _make_upstream_model("gpt-5.6-terra")
    await registry.update({"plus": [sol, terra]})
    await registry.update({"plus": [terra]})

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
            "name": "retained-codex-visibility",
            "allowedModels": ["gpt-5.6-terra"],
            "applyToCodexModel": True,
        },
    )
    assert created.status_code == 200

    resp = await async_client.get(
        "/backend-api/codex/models",
        headers={"Authorization": f"Bearer {created.json()['key']}"},
    )
    entries = {item["slug"]: item for item in resp.json()["models"]}
    assert entries["gpt-5.6-terra"]["visibility"] == "list"
    assert entries["gpt-5.6-sol"]["visibility"] == "hide"
    assert entries["gpt-5.6-sol"]["base_instructions"] == "retained sol"


@pytest.mark.asyncio
async def test_hidden_same_slug_source_does_not_shadow_retained_metadata_for_codex_visibility_allowlist(
    async_client,
):
    registry = get_model_registry()
    sol = _make_upstream_model(
        "gpt-5.6-sol",
        base_instructions="retained sol metadata",
        raw={"use_responses_lite": True},
    )
    terra = _make_upstream_model("gpt-5.6-terra")
    await registry.update({"plus": [sol, terra]})
    await registry.update({"plus": [terra]})
    await _create_model_source(
        async_client,
        name="hidden-same-slug-sol-source",
        model="gpt-5.6-sol",
        supports_responses=True,
    )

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
            "name": "retained-codex-visibility-alias",
            "allowedModels": ["gpt-5.6-sol-extra-high-fast"],
            "applyToCodexModel": True,
        },
    )
    assert created.status_code == 200

    resp = await async_client.get(
        "/backend-api/codex/models",
        headers={"Authorization": f"Bearer {created.json()['key']}"},
    )

    assert resp.status_code == 200
    entries = {item["slug"]: item for item in resp.json()["models"]}
    assert entries["gpt-5.6-sol"]["visibility"] == "hide"
    assert entries["gpt-5.6-sol"]["base_instructions"] == "retained sol metadata"
    assert entries["gpt-5.6-sol"]["use_responses_lite"] is True
    assert "gpt-5.6-sol" not in {item["id"] for item in resp.json()["data"]}


@pytest.mark.asyncio
async def test_v1_model_retrieve_returns_exact_catalog_item_and_ignores_client_version(async_client):
    await _populate_test_registry()

    list_resp = await async_client.get("/v1/models")
    assert list_resp.status_code == 200
    expected = next(item for item in list_resp.json()["data"] if item["id"] == "gpt-5.2")

    single_resp = await async_client.get("/v1/models/gpt-5.2")
    assert single_resp.status_code == 200
    assert single_resp.json() == expected

    # Even with client_version set, /v1/models/{model_id} must return the OpenAI
    # model object rather than switching to the Codex catalog envelope.
    codex_param_resp = await async_client.get("/v1/models/gpt-5.2", params={"client_version": "0.144.1"})
    assert codex_param_resp.status_code == 200
    assert codex_param_resp.json() == expected
    assert codex_param_resp.json()["object"] == "model"


@pytest.mark.asyncio
async def test_v1_models_trailing_slash_preserves_list_behavior(async_client):
    await _populate_test_registry()

    canonical_list = await async_client.get("/v1/models")
    slash_list = await async_client.get("/v1/models/")
    assert canonical_list.status_code == slash_list.status_code == 200
    assert slash_list.json() == canonical_list.json()

    canonical_codex = await async_client.get("/v1/models", params={"client_version": "0.144.1"})
    slash_codex = await async_client.get("/v1/models/", params={"client_version": "0.144.1"})
    assert canonical_codex.status_code == slash_codex.status_code == 200
    assert slash_codex.json() == canonical_codex.json()


@pytest.mark.asyncio
async def test_v1_model_retrieve_created_timestamp_is_stable_across_clock_ticks(async_client, monkeypatch):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-5.3-codex", raw={"created": 1_700_000_123}),
    ]
    await registry.update({"plus": models, "pro": models})

    times = iter([1_700_000_000.0, 1_700_000_005.0, 1_700_000_010.0])
    monkeypatch.setattr(proxy_api.time, "time", lambda: next(times, 1_700_000_015.0))

    list_resp = await async_client.get("/v1/models")
    assert list_resp.status_code == 200
    by_id = {item["id"]: item for item in list_resp.json()["data"]}
    assert by_id["gpt-5.2"]["created"] == 0
    assert by_id["gpt-5.3-codex"]["created"] == 1_700_000_123

    first_single = await async_client.get("/v1/models/gpt-5.2")
    assert first_single.status_code == 200
    assert first_single.json() == by_id["gpt-5.2"]

    second_single = await async_client.get("/v1/models/gpt-5.3-codex")
    assert second_single.status_code == 200
    assert second_single.json() == by_id["gpt-5.3-codex"]


@pytest.mark.asyncio
async def test_v1_model_retrieve_uses_bootstrap_catalog_when_registry_not_populated(async_client):
    registry = get_model_registry()
    registry._snapshot = None

    list_resp = await async_client.get("/v1/models")
    assert list_resp.status_code == 200
    expected = next(item for item in list_resp.json()["data"] if item["id"] == "gpt-5.6-luna")

    single_resp = await async_client.get("/v1/models/gpt-5.6-luna")
    assert single_resp.status_code == 200
    assert single_resp.json() == expected


@pytest.mark.asyncio
async def test_v1_model_retrieve_unknown_or_hidden_model_returns_model_not_found(async_client):
    registry = get_model_registry()
    models = [
        _make_upstream_model("gpt-5.2"),
        _make_upstream_model("gpt-hidden", supported_in_api=False),
    ]
    await registry.update({"plus": models, "pro": models})

    for slug in ("does-not-exist", "gpt-hidden"):
        resp = await async_client.get(f"/v1/models/{slug}")
        assert resp.status_code == 404
        error = resp.json()["error"]
        assert error["code"] == "model_not_found"
        assert error["type"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_v1_model_retrieve_respects_api_key_allowlist(async_client):
    await _populate_test_registry()
    await _create_model_source(async_client, name="alias-source", model="gpt-5-high")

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

    created = await async_client.post(
        "/api/api-keys/",
        json={"name": "allowlist-retrieve-key", "allowedModels": ["gpt-5.2"]},
    )
    assert created.status_code == 200
    headers = {"Authorization": f"Bearer {created.json()['key']}"}

    allowed_resp = await async_client.get("/v1/models/gpt-5.2", headers=headers)
    assert allowed_resp.status_code == 200
    assert allowed_resp.json()["id"] == "gpt-5.2"

    excluded_resp = await async_client.get("/v1/models/gpt-5.3-codex", headers=headers)
    assert excluded_resp.status_code == 404
    assert excluded_resp.json()["error"]["code"] == "model_not_found"

    canonical_source_key = await async_client.post(
        "/api/api-keys/",
        json={"name": "canonical-source-retrieve-key", "allowedModels": ["gpt-5"]},
    )
    assert canonical_source_key.status_code == 200
    source_excluded = await async_client.get(
        "/v1/models/gpt-5-high",
        headers={"Authorization": f"Bearer {canonical_source_key.json()['key']}"},
    )
    assert source_excluded.status_code == 404
    assert source_excluded.json()["error"]["code"] == "model_not_found"


@pytest.mark.asyncio
async def test_v1_model_retrieve_respects_source_assignment_and_slash_slugs(async_client):
    first_source_id = await _create_model_source(async_client, name="org-visible", model="org/vllm-visible")
    await _create_model_source(async_client, name="org-hidden", model="org/vllm-hidden")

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

    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "source-retrieve-key",
            "assignedSourceIds": [first_source_id],
        },
    )
    assert created.status_code == 200
    headers = {"Authorization": f"Bearer {created.json()['key']}"}

    unauth_resp = await async_client.get("/v1/models/org/vllm-visible")
    assert unauth_resp.status_code == 401

    list_resp = await async_client.get("/v1/models", headers=headers)
    assert list_resp.status_code == 200
    expected = next(item for item in list_resp.json()["data"] if item["id"] == "org/vllm-visible")

    visible_resp = await async_client.get("/v1/models/org/vllm-visible", headers=headers)
    assert visible_resp.status_code == 200
    assert visible_resp.json() == expected

    hidden_resp = await async_client.get("/v1/models/org/vllm-hidden", headers=headers)
    assert hidden_resp.status_code == 404
    assert hidden_resp.json()["error"]["code"] == "model_not_found"


@pytest.mark.asyncio
async def test_v1_models_list_and_retrieve_ignore_non_finite_source_created_timestamp(async_client):
    await _populate_test_registry()
    await _create_model_source(
        async_client,
        name="inf-created-source",
        model="vllm-inf-created",
        raw_metadata_json='{"created":1e309}',
    )
    await _create_model_source(
        async_client,
        name="finite-created-source",
        model="vllm-finite-created",
        raw_metadata_json='{"created":1700000123.5}',
    )

    list_resp = await async_client.get("/v1/models")
    assert list_resp.status_code == 200
    by_id = {item["id"]: item for item in list_resp.json()["data"]}
    assert by_id["vllm-inf-created"]["created"] == 0
    assert by_id["vllm-finite-created"]["created"] == 1_700_000_123

    unrelated_resp = await async_client.get("/v1/models/gpt-5.2")
    assert unrelated_resp.status_code == 200
    assert unrelated_resp.json() == by_id["gpt-5.2"]

    inf_resp = await async_client.get("/v1/models/vllm-inf-created")
    assert inf_resp.status_code == 200
    assert inf_resp.json() == by_id["vllm-inf-created"]

    finite_resp = await async_client.get("/v1/models/vllm-finite-created")
    assert finite_resp.status_code == 200
    assert finite_resp.json() == by_id["vllm-finite-created"]
