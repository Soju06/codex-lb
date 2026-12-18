from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import cast

import pytest

from app.core.exceptions import ProxyModelNotAllowed, ProxyReasoningEffortNotAllowed
from app.core.openai.exceptions import ClientPayloadError
from app.core.openai.model_registry import ModelRegistry
from app.core.openai.requests import ResponsesCompactRequest, ResponsesRequest, normalize_reasoning_aliases
from app.core.types import JsonValue
from app.db.models import ModelSource
from app.modules.api_keys.service import ApiKeyData
from app.modules.proxy.api import _shape_source_responses_payload
from app.modules.proxy.request_policy import (
    apply_api_key_enforcement,
    apply_api_key_enforcement_to_chat_payload,
    client_reasoning_effort_for_log,
    normalize_source_reasoning_aliases,
    responses_source_route_excluded,
    retain_configuration_update_effort,
    validate_model_access,
)


@pytest.mark.parametrize(
    ("alias", "canonical", "expected_effort", "expected_service_tier"),
    [
        ("gpt-6-astra-extra-high-fast", "gpt-6-astra", "high", "priority"),
        ("gpt-6-astra-medium", "gpt-6-astra", "medium", None),
        ("gpt-5-extra", "gpt-5", "high", None),
        ("gpt-5.1-low", "gpt-5.1", "low", None),
        ("gpt-5.2-medium-fast", "gpt-5.2", "medium", "priority"),
        ("gpt-5.3-priority", "gpt-5.3", None, "priority"),
        ("gpt-5.4-xhigh", "gpt-5.4", "high", None),
        ("gpt-5.4-mini-high", "gpt-5.4-mini", "high", None),
        ("gpt-5.3-codex-fast", "gpt-5.3-codex", None, "priority"),
        ("gpt-5.1-codex-mini-extra-fast", "gpt-5.1-codex-mini", "high", "priority"),
        ("gpt-5.5-extra", "gpt-5.5", "high", None),
        ("gpt-5.5-extra-high-fast", "gpt-5.5", "high", "priority"),
        ("gpt-5.6-sol-extra-high-fast", "gpt-5.6-sol", "high", "priority"),
        ("gpt-5.6-sol-xhigh", "gpt-5.6-sol", "high", None),
        ("gpt-5.6-terra-extra-high-fast", "gpt-5.6-terra", "high", "priority"),
        ("gpt-5.6-terra-medium", "gpt-5.6-terra", "medium", None),
        ("gpt-5.6-luna-extra-high-fast", "gpt-5.6-luna", "high", "priority"),
        ("gpt-5.6-luna-low-fast", "gpt-5.6-luna", "low", "priority"),
    ],
)
def test_gpt5_cursor_aliases_target_canonical_models(
    alias: str,
    canonical: str,
    expected_effort: str | None,
    expected_service_tier: str | None,
) -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": alias,
            "instructions": "",
            "input": [],
            "reasoning": {"effort": "low"},
        }
    )

    apply_api_key_enforcement(request, None)

    assert request.model == canonical
    if expected_effort is not None:
        assert request.reasoning is not None
        assert request.reasoning.effort == expected_effort
    assert request.service_tier == expected_service_tier


def test_fast_mode_prohibition_keeps_harness_model_and_reasoning_but_omits_priority() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol-xhigh-fast",
            "instructions": "",
            "input": [],
        }
    )

    apply_api_key_enforcement(request, None, prohibit_fast_mode=True)

    assert request.model == "gpt-5.6-sol"
    assert request.reasoning is not None
    assert request.reasoning.effort == "high"
    assert request.service_tier is None


def test_fast_mode_prohibition_keeps_explicit_service_tier() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol-xhigh-fast",
            "instructions": "",
            "input": [],
            "service_tier": "flex",
        }
    )

    apply_api_key_enforcement(request, None, prohibit_fast_mode=True)

    assert request.service_tier == "flex"


@pytest.mark.parametrize("request_type", [ResponsesRequest, ResponsesCompactRequest])
@pytest.mark.parametrize("service_tier", ["priority", "fast"])
def test_fast_mode_prohibition_strips_explicit_priority_service_tier(
    request_type: type[ResponsesRequest] | type[ResponsesCompactRequest],
    service_tier: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    request = request_type.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "service_tier": service_tier,
        }
    )
    caplog.set_level("INFO", logger="app.modules.proxy.request_policy")

    apply_api_key_enforcement(request, None, prohibit_fast_mode=True)

    assert request.service_tier is None
    assert "fast_mode_service_tier_prohibited" in caplog.text
    assert "stripped_service_tier=priority" in caplog.text


def test_fast_mode_prohibition_overrides_api_key_enforced_priority() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "service_tier": "flex",
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-priority",
            enforced_model=None,
            enforced_reasoning_effort=None,
            enforced_service_tier="priority",
            allowed_reasoning_efforts=None,
        ),
    )

    result = apply_api_key_enforcement(request, api_key, prohibit_fast_mode=True)

    assert result.service_tier_was_enforced is False
    assert request.service_tier is None


def test_disabled_fast_mode_prohibition_preserves_explicit_priority() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "service_tier": "priority",
        }
    )

    apply_api_key_enforcement(request, None, prohibit_fast_mode=False)

    assert request.service_tier == "priority"


def test_minimal_reasoning_alias_uses_upstream_safe_fallback() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.1-minimal",
            "instructions": "",
            "input": [],
        }
    )

    apply_api_key_enforcement(request, None)

    assert request.model == "gpt-5.1"
    assert request.reasoning is not None
    assert request.reasoning.effort == "low"


def test_unknown_gpt5_suffix_is_not_rewritten() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.5-preview",
            "instructions": "",
            "input": [],
        }
    )

    apply_api_key_enforcement(request, None)

    assert request.model == "gpt-5.5-preview"
    assert request.reasoning is None
    assert request.service_tier is None


@pytest.mark.parametrize("model", ["gpt-6-astra-ultra", "gpt-5.6-sol-ultra"])
def test_ultra_suffix_is_not_rewritten(model: str) -> None:
    # The Cursor-style suffix grammar has no ``ultra``/``max`` reasoning
    # tokens (they are not effort levels every known GPT-family base supports;
    # e.g. gpt-5.6-luna has no ``ultra``), so an ``ultra``-suffixed label is
    # an unknown alias and must pass through unchanged.
    request = ResponsesRequest.model_validate(
        {
            "model": model,
            "instructions": "",
            "input": [],
        }
    )

    apply_api_key_enforcement(request, None)

    assert request.model == model
    assert request.reasoning is None
    assert request.service_tier is None


def test_enforced_non_lite_model_rejects_responses_lite_payload() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [{"type": "custom", "name": "exec"}],
                }
            ],
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-non-lite",
            enforced_model="gpt-5.5",
            enforced_reasoning_effort=None,
            enforced_service_tier=None,
        ),
    )
    registry = cast(
        ModelRegistry,
        SimpleNamespace(
            get_models_for_metadata=lambda: {"gpt-5.5": SimpleNamespace(raw={"use_responses_lite": False})}
        ),
    )

    with pytest.raises(ProxyModelNotAllowed, match="does not support Responses Lite") as raised:
        apply_api_key_enforcement(request, api_key, registry=registry)

    assert raised.value.code == "responses_lite_model_mismatch"


def test_alias_equivalent_enforced_non_lite_model_rejects_responses_lite_payload() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.5-extra-high-fast",
            "instructions": "",
            "input": [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [{"type": "custom", "name": "exec"}],
                }
            ],
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-alias-equivalent-non-lite",
            enforced_model="gpt-5.5",
            enforced_reasoning_effort=None,
            enforced_service_tier=None,
        ),
    )
    registry = cast(
        ModelRegistry,
        SimpleNamespace(
            get_models_for_metadata=lambda: {"gpt-5.5": SimpleNamespace(raw={"use_responses_lite": False})}
        ),
    )

    with pytest.raises(ProxyModelNotAllowed, match="does not support Responses Lite") as raised:
        apply_api_key_enforcement(request, api_key, registry=registry)

    assert request.model == "gpt-5.5"
    assert raised.value.code == "responses_lite_model_mismatch"


def test_model_access_accepts_allowed_canonical_model_alias() -> None:
    api_key = cast(ApiKeyData, SimpleNamespace(allowed_models=frozenset({"gpt-5.5"})))

    validate_model_access(api_key, "gpt-5.5-extra-high-fast")


def test_model_access_accepts_allowed_canonical_gpt56_model_alias() -> None:
    api_key = cast(ApiKeyData, SimpleNamespace(allowed_models=frozenset({"gpt-5.6-sol"})))

    validate_model_access(api_key, "gpt-5.6-sol-extra-high-fast")


def test_model_access_accepts_allowed_qualified_canonical_model_alias() -> None:
    api_key = cast(ApiKeyData, SimpleNamespace(allowed_models=frozenset({"gpt-5.4-mini"})))

    validate_model_access(api_key, "gpt-5.4-mini-high")


def test_model_access_accepts_allowed_cursor_alias_for_canonical_model() -> None:
    api_key = cast(ApiKeyData, SimpleNamespace(allowed_models=frozenset({"gpt-5.4-mini-high"})))

    validate_model_access(api_key, "gpt-5.4-mini")


def test_model_access_rejects_alias_when_canonical_model_not_allowed() -> None:
    api_key = cast(ApiKeyData, SimpleNamespace(allowed_models=frozenset({"gpt-5.2"})))

    with pytest.raises(ProxyModelNotAllowed):
        validate_model_access(api_key, "gpt-5.5-extra")


def test_reasoning_effort_allowlist_rejects_max_before_wire_normalization() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "reasoning": {"effort": "max"},
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-reasoning-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["minimal", "low", "medium", "high", "xhigh"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match="max") as raised:
        apply_api_key_enforcement(request, api_key)

    assert raised.value.code == "reasoning_effort_not_allowed"
    assert raised.value.param == "reasoning.effort"
    assert request.reasoning is not None
    assert request.reasoning.effort == "max"


def test_reasoning_effort_allowlist_uses_client_plane_model_alias() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol-xhigh",
            "instructions": "",
            "input": [],
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-alias-reasoning-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["xhigh"],
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement(request, api_key)

    assert request.model == "gpt-5.6-sol"
    assert request.reasoning is not None
    assert request.reasoning.effort == "high"


def test_reasoning_effort_allowlist_preserves_client_alias_when_model_is_enforced() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol-xhigh",
            "instructions": "",
            "input": [],
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-plain-model-reasoning-policy",
            enforced_model="gpt-5.6-sol",
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["xhigh"],
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement(request, api_key)

    assert request.model == "gpt-5.6-sol"
    assert request.reasoning is not None
    assert request.reasoning.effort == "high"


def test_reasoning_effort_allowlist_is_idempotent_after_wire_normalization() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol-xhigh",
            "instructions": "",
            "input": [],
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-idempotent-reasoning-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["xhigh"],
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement(request, api_key)
    apply_api_key_enforcement(request, api_key)


@pytest.mark.parametrize(
    ("field", "value", "expected_effort"),
    [
        ("reasoningEffort", "max", "max"),
        ("reasoning_effort", "max", "max"),
        ("thinking", "minimal", "minimal"),
        ("thinking", {"effort": "max", "summary": "auto"}, "max"),
        ("enable_thinking", True, "medium"),
    ],
)
def test_reasoning_effort_allowlist_checks_responses_alias_fields(
    field: str,
    value: JsonValue,
    expected_effort: str,
) -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            field: value,
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-responses-alias-reasoning-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match=expected_effort):
        apply_api_key_enforcement(request, api_key)


@pytest.mark.parametrize(
    "request_type",
    [
        pytest.param(ResponsesRequest, id="responses-and-websocket"),
        pytest.param(ResponsesCompactRequest, id="compact"),
    ],
)
def test_provider_reasoning_alias_runs_subscription_wire_fallback(request_type) -> None:
    request = request_type.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "thinking": "minimal",
        }
    )

    apply_api_key_enforcement(request, None)

    assert request.reasoning is not None
    assert request.reasoning.effort == "low"
    assert request.to_payload()["reasoning"] == {"effort": "low"}


def test_reasoning_effort_allowlist_ignores_blank_alias_before_thinking_effort() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "reasoningEffort": " ",
            "thinking": "max",
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-blank-reasoning-alias-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match="max"):
        apply_api_key_enforcement(request, api_key)


@pytest.mark.parametrize(
    "disabled_thinking",
    [False, "disabled", "false", "off", {"type": "disabled"}, {"enabled": False}],
)
def test_reasoning_effort_allowlist_checks_enabled_alias_after_disabled_thinking(
    disabled_thinking: JsonValue,
) -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "thinking": disabled_thinking,
            "enable_thinking": True,
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-conflicting-thinking-alias-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match="medium"):
        apply_api_key_enforcement(request, api_key)


@pytest.mark.parametrize(
    ("thinking", "enable_thinking"),
    [
        ({"summary": "auto", "enabled": True}, None),
        ({"summary": "auto", "type": "enabled"}, None),
        ({"summary": "auto"}, True),
    ],
)
def test_reasoning_effort_allowlist_checks_enabled_thinking_with_metadata(
    thinking: JsonValue,
    enable_thinking: bool | None,
) -> None:
    request_payload: dict[str, JsonValue] = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [],
        "thinking": thinking,
    }
    if enable_thinking is not None:
        request_payload["enable_thinking"] = enable_thinking
    request = ResponsesRequest.model_validate(request_payload)
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-thinking-metadata-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match="medium"):
        apply_api_key_enforcement(request, api_key)


@pytest.mark.parametrize("request_type", [ResponsesRequest, ResponsesCompactRequest])
@pytest.mark.parametrize(
    ("alias_effort", "wire_effort"),
    [("minimal", "low"), ("ultra", "max"), ("persistent", "disabled")],
)
def test_reasoning_aliases_receive_wire_normalization_after_allowlist(
    request_type,
    alias_effort: str,
    wire_effort: str,
) -> None:
    request = request_type.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "hi",
            "input": [],
            "reasoningEffort": alias_effort,
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-reasoning-alias-wire-normalization",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=[alias_effort],
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement(request, api_key)

    assert request.reasoning is not None
    assert request.reasoning.effort == wire_effort


@pytest.mark.parametrize(
    "request_type",
    [
        pytest.param(ResponsesRequest, id="responses-and-websocket"),
        pytest.param(ResponsesCompactRequest, id="compact"),
    ],
)
def test_allowed_canonical_reasoning_effort_is_normalized_for_subscription_wire(request_type) -> None:
    request = request_type.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "hi",
            "input": [],
            "reasoning": {"effort": " LOW "},
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-canonical-reasoning-wire-normalization",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low"],
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement(request, api_key)

    assert request.reasoning is not None
    assert request.reasoning.effort == "low"
    assert request.to_payload()["reasoning"] == {"effort": "low"}


def test_reasoning_effort_allowlist_checks_explicit_effort_with_fast_model_alias() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol-fast",
            "instructions": "",
            "input": [],
            "reasoning": {"effort": "max"},
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-fast-alias-reasoning-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match="max"):
        apply_api_key_enforcement(request, api_key)


def test_reasoning_effort_allowlist_checks_alias_effort_from_enforced_model() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-model-reasoning-policy",
            enforced_model="gpt-5.6-sol-xhigh",
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match="xhigh"):
        apply_api_key_enforcement(request, api_key)


def test_reasoning_effort_allowlist_allows_alias_effort_from_enforced_model() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-model-allowed-reasoning-policy",
            enforced_model="gpt-5.6-sol-xhigh",
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["xhigh"],
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement(request, api_key)

    assert request.model == "gpt-5.6-sol"
    assert request.reasoning is not None
    assert request.reasoning.effort == "high"


@pytest.mark.parametrize(
    ("requested_effort", "allowed_effort"),
    [
        ("xhigh", "high"),
        ("high", "xhigh"),
        ("ultra", "max"),
        ("max", "ultra"),
    ],
)
def test_reasoning_effort_allowlist_keeps_client_plane_efforts_distinct(
    requested_effort: str,
    allowed_effort: str,
) -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "reasoning": {"effort": requested_effort},
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-ultra-reasoning-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=[allowed_effort],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match=requested_effort):
        apply_api_key_enforcement(request, api_key)


def test_source_chat_reasoning_aliases_remain_unchanged_without_policy() -> None:
    payload: dict[str, JsonValue] = {
        "reasoning_effort": "ultra",
        "reasoningEffort": "ultra",
        "thinking": {"effort": "ultra", "summary": "auto"},
        "reasoning": {"effort": "ultra", "summary": "auto"},
    }

    apply_api_key_enforcement_to_chat_payload(payload, None)

    assert payload == {
        "reasoning_effort": "ultra",
        "reasoningEffort": "ultra",
        "thinking": {"effort": "ultra", "summary": "auto"},
        "reasoning": {"effort": "ultra", "summary": "auto"},
    }


def test_source_chat_reasoning_policy_aligns_conflicting_aliases() -> None:
    payload: dict[str, JsonValue] = {
        "reasoning_effort": "low",
        "reasoningEffort": "low",
        "thinking": {"effort": "ultra", "summary": "auto", "type": "budget", "budget": 4096},
        "enable_thinking": True,
        "reasoning": {"effort": "ultra", "summary": "auto"},
    }

    apply_api_key_enforcement_to_chat_payload(payload, None, allowed_reasoning_effort="low")

    assert payload == {
        "reasoning_effort": "low",
        "reasoningEffort": "low",
        "thinking": {"effort": "low", "summary": "auto", "type": "budget", "budget": 4096},
        "reasoning": {"effort": "low", "summary": "auto"},
    }


@pytest.mark.parametrize("inactive_selector", [{"type": "disabled"}, {"enabled": False}])
def test_source_chat_reasoning_policy_removes_inactive_selector_from_explicit_thinking(
    inactive_selector: dict[str, JsonValue],
) -> None:
    payload: dict[str, JsonValue] = {
        "thinking": {"effort": "low", **inactive_selector, "vendor_hint": "keep"},
    }

    apply_api_key_enforcement_to_chat_payload(payload, None, allowed_reasoning_effort="low")

    assert payload == {"thinking": {"effort": "low", "vendor_hint": "keep"}}


@pytest.mark.parametrize("effort", ["minimal", "xhigh"])
def test_source_chat_reasoning_policy_preserves_client_plane_effort(effort: str) -> None:
    payload: dict[str, JsonValue] = {"reasoning_effort": "low"}

    apply_api_key_enforcement_to_chat_payload(payload, None, allowed_reasoning_effort=effort)

    assert payload == {
        "reasoning_effort": effort,
    }


def test_source_chat_reasoning_policy_preserves_caller_alias_set() -> None:
    payload: dict[str, JsonValue] = {"thinking": "ultra"}

    apply_api_key_enforcement_to_chat_payload(payload, None, allowed_reasoning_effort="ultra")

    assert payload == {"thinking": "max"}


def test_source_chat_reasoning_policy_preserves_authorized_enable_thinking() -> None:
    payload: dict[str, JsonValue] = {"enable_thinking": True}

    apply_api_key_enforcement_to_chat_payload(payload, None, allowed_reasoning_effort="medium")

    assert payload == {"enable_thinking": True}


@pytest.mark.parametrize(
    "thinking",
    [
        {"type": "enabled", "budget_tokens": 2048},
        {"enabled": True, "summary": "auto", "vendor_hint": "keep"},
    ],
)
def test_source_chat_reasoning_policy_preserves_implicit_thinking_object(thinking: dict[str, JsonValue]) -> None:
    payload: dict[str, JsonValue] = {"thinking": thinking}

    apply_api_key_enforcement_to_chat_payload(payload, None, allowed_reasoning_effort="medium")

    assert payload == {"thinking": thinking}


def test_source_chat_reasoning_policy_strips_blank_effort_from_implicit_thinking_object() -> None:
    payload: dict[str, JsonValue] = {
        "thinking": {"effort": " ", "enabled": True, "budget_tokens": 2048, "vendor_hint": "keep"}
    }

    apply_api_key_enforcement_to_chat_payload(payload, None, allowed_reasoning_effort="medium")

    assert payload == {"thinking": {"enabled": True, "budget_tokens": 2048, "vendor_hint": "keep"}}


@pytest.mark.parametrize("thinking", [{"enabled": False}, {"type": "disabled"}])
def test_source_chat_reasoning_policy_drops_inactive_thinking_object_beside_enable_alias(
    thinking: dict[str, JsonValue],
) -> None:
    payload: dict[str, JsonValue] = {"thinking": thinking, "enable_thinking": True}

    apply_api_key_enforcement_to_chat_payload(payload, None, allowed_reasoning_effort="medium")

    assert payload == {"enable_thinking": True}


def test_source_chat_reasoning_policy_drops_conflicting_implicit_thinking_object() -> None:
    payload: dict[str, JsonValue] = {
        "reasoning_effort": "low",
        "thinking": {"type": "enabled", "budget_tokens": 2048},
    }

    apply_api_key_enforcement_to_chat_payload(payload, None, allowed_reasoning_effort="low")

    assert payload == {"reasoning_effort": "low"}


def test_source_reasoning_policy_preserves_effortless_thinking_beside_enable_alias() -> None:
    thinking: dict[str, JsonValue] = {"type": "adaptive", "budget_tokens": 2048}
    payload: dict[str, JsonValue] = {
        "reasoning": {"effort": "low"},
        "thinking": thinking,
        "enable_thinking": True,
    }

    normalize_source_reasoning_aliases(payload)

    assert payload == {"reasoning": {"effort": "low"}, "thinking": thinking}


def test_source_reasoning_policy_strips_blank_effort_from_preserved_thinking() -> None:
    payload: dict[str, JsonValue] = {
        "reasoning": {"effort": "low"},
        "thinking": {"effort": " ", "type": "adaptive", "vendor_hint": "keep"},
    }

    normalize_source_reasoning_aliases(payload)

    assert payload == {
        "reasoning": {"effort": "low"},
        "thinking": {"type": "adaptive", "vendor_hint": "keep"},
    }


@pytest.mark.parametrize("thinking", [False, {"type": "disabled"}, {"enabled": False}])
def test_source_reasoning_policy_drops_inactive_thinking_beside_enable_alias(thinking: JsonValue) -> None:
    payload: dict[str, JsonValue] = {"thinking": thinking, "enable_thinking": True}

    normalize_source_reasoning_aliases(payload)

    assert payload == {"reasoning": {"effort": "medium"}}


def test_source_chat_reasoning_policy_materializes_model_alias_effort_for_canonical_source() -> None:
    payload: dict[str, JsonValue] = {}

    apply_api_key_enforcement_to_chat_payload(
        payload,
        None,
        allowed_reasoning_effort="xhigh",
        materialize_allowed_reasoning_effort=True,
    )

    assert payload == {"reasoning_effort": "xhigh"}


def _responses_request_with_input(input_value: object, model: str = "gpt-5") -> ResponsesRequest:
    return ResponsesRequest.model_validate({"model": model, "instructions": "", "input": input_value})


def test_source_route_excluded_is_false_for_plain_turns() -> None:
    request = _responses_request_with_input([{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}])

    assert responses_source_route_excluded(request) is False


@pytest.mark.parametrize(
    "previous_response_id",
    [
        "resp_0ba42212936dca97016a0d52aec2588191bc2499d3088e4e3e",
        "resp_source_owned_continuation",
    ],
)
def test_source_route_excluded_does_not_infer_previous_response_ownership(previous_response_id: str) -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5",
            "instructions": "",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
            "previous_response_id": previous_response_id,
        }
    )

    assert responses_source_route_excluded(request) is False


def test_source_route_excluded_is_false_for_blank_previous_response_id() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5",
            "instructions": "",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
            "previous_response_id": "   ",
        }
    )

    assert request.previous_response_id is None
    assert responses_source_route_excluded(request) is False


def test_source_route_excluded_for_input_file_references() -> None:
    request = _responses_request_with_input(
        [{"role": "user", "content": [{"type": "input_file", "file_id": "file_123"}]}]
    )

    assert responses_source_route_excluded(request) is True


def test_source_route_excluded_for_terminal_compaction_trigger() -> None:
    request = _responses_request_with_input(
        [
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            {"type": "compaction_trigger"},
        ]
    )

    assert responses_source_route_excluded(request) is True
    assert responses_source_route_excluded(request, exclude_compaction=False) is False


def test_source_route_excluded_raises_for_malformed_compaction_trigger() -> None:
    request = _responses_request_with_input(
        [
            {"type": "compaction_trigger"},
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ]
    )

    with pytest.raises(ClientPayloadError):
        responses_source_route_excluded(request)


def _configuration_update_item(effort: str) -> dict[str, JsonValue]:
    return {"type": "configuration_update", "reasoning": {"effort": effort}}


def test_configuration_update_is_the_effective_client_effort() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "reasoning": {"effort": "none", "summary": "auto"},
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                _configuration_update_item("low"),
            ],
        }
    )

    apply_api_key_enforcement(request, None)

    # The update outranks the request-level field, and the request-level field
    # stays untouched so the prompt prefix keeps caching.
    assert client_reasoning_effort_for_log(request) == "low"
    assert request.reasoning is not None
    assert request.reasoning.effort == "none"


def test_configuration_update_outranks_model_alias_effort_for_logging() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol-xhigh",
            "instructions": "",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                _configuration_update_item("low"),
            ],
        }
    )

    apply_api_key_enforcement(request, None)

    # The alias keeps materializing into the request-level field, but the
    # later update is the client's effective selection for observability.
    assert client_reasoning_effort_for_log(request) == "low"


def test_configuration_update_last_item_wins() -> None:
    request = _responses_request_with_input(
        [
            _configuration_update_item("low"),
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            _configuration_update_item("high"),
        ]
    )

    apply_api_key_enforcement(request, None)

    assert client_reasoning_effort_for_log(request) == "high"


def test_configuration_update_log_effort_survives_owner_forwarding() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "reasoning": {"effort": "low"},
            "input": [_configuration_update_item("high"), _configuration_update_item("ultra")],
        }
    )
    apply_api_key_enforcement(request, None)
    forwarded = ResponsesRequest.model_validate_json(request.model_dump_json())
    assert client_reasoning_effort_for_log(request) == "max"
    assert client_reasoning_effort_for_log(forwarded) == "max"
    assert forwarded.reasoning is not None
    assert forwarded.reasoning.effort == "low"


@pytest.mark.parametrize(
    ("update_effort", "expected_log_effort"),
    [("ultra", "max"), ("minimal", "low"), ("xhigh", "xhigh")],
)
def test_configuration_update_log_value_keeps_wire_safe_mapping(update_effort: str, expected_log_effort: str) -> None:
    request = _responses_request_with_input([_configuration_update_item(update_effort)])

    apply_api_key_enforcement(request, None)

    assert client_reasoning_effort_for_log(request) == expected_log_effort


def test_reasoning_effort_allowlist_rejects_disallowed_configuration_update() -> None:
    request = _responses_request_with_input(
        [
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            _configuration_update_item("max"),
        ]
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-update-reasoning-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low", "medium", "high", "xhigh"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match="max") as raised:
        apply_api_key_enforcement(request, api_key)

    assert raised.value.code == "reasoning_effort_not_allowed"
    assert client_reasoning_effort_for_log(request) == "max"


def test_reasoning_effort_allowlist_rejects_update_that_outranks_allowed_alias() -> None:
    request = _responses_request_with_input([_configuration_update_item("max")], model="gpt-5.6-sol-xhigh")
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-update-outranks-alias-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low", "xhigh"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match="max") as raised:
        apply_api_key_enforcement(request, api_key)

    assert raised.value.code == "reasoning_effort_not_allowed"


def test_reasoning_effort_allowlist_accepts_allowed_configuration_update() -> None:
    request = _responses_request_with_input([_configuration_update_item("medium")])
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-update-allowed-reasoning-policy",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["medium"],
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement(request, api_key)

    assert client_reasoning_effort_for_log(request) == "medium"


def test_enforced_effort_rejects_conflicting_configuration_update() -> None:
    request = _responses_request_with_input([_configuration_update_item("high")])
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-conflicts-with-update",
            enforced_model=None,
            enforced_reasoning_effort="low",
            allowed_reasoning_efforts=None,
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed) as raised:
        apply_api_key_enforcement(request, api_key)

    assert raised.value.code == "reasoning_effort_not_allowed"


def test_enforced_effort_accepts_matching_configuration_update() -> None:
    request = _responses_request_with_input([_configuration_update_item("high")])
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-matches-update",
            enforced_model=None,
            enforced_reasoning_effort="high",
            allowed_reasoning_efforts=None,
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement(request, api_key)

    assert client_reasoning_effort_for_log(request) == "high"


def test_log_effort_falls_back_to_request_level_effort_without_updates() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "reasoning": {"effort": "low"},
            "input": [],
        }
    )

    apply_api_key_enforcement(request, None)

    assert client_reasoning_effort_for_log(request) == "low"


def test_retain_configuration_update_effort_survives_prefix_trim_on_forwarded_request() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "reasoning": {"effort": "low"},
            "input": [
                _configuration_update_item("high"),
                {"role": "user", "content": [{"type": "input_text", "text": "next"}]},
            ],
        }
    )
    forwarded = ResponsesRequest.model_validate_json(request.model_dump_json())

    assert retain_configuration_update_effort(forwarded) == "high"
    assert isinstance(forwarded.input, list)
    trimmed = forwarded.model_copy(update={"input": forwarded.input[1:]})

    assert client_reasoning_effort_for_log(trimmed) == "high"


@pytest.mark.parametrize(
    ("request_reasoning", "allowed_efforts"),
    [
        ({"effort": "low"}, None),
        ({"effort": "low"}, ["low", "high"]),
        (None, None),
        (None, ["low", "high"]),
    ],
)
def test_shape_source_responses_payload_preserves_request_level_effort_with_configuration_update(
    request_reasoning: dict[str, str] | None,
    allowed_efforts: list[str] | None,
) -> None:
    payload_data: dict[str, object] = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            _configuration_update_item("high"),
            {"role": "user", "content": [{"type": "input_text", "text": "next"}]},
        ],
    }
    if request_reasoning is not None:
        payload_data["reasoning"] = request_reasoning
    request = ResponsesRequest.model_validate(payload_data)
    api_key = (
        None
        if allowed_efforts is None
        else cast(
            ApiKeyData,
            SimpleNamespace(
                id="key-source-update",
                enforced_model=None,
                enforced_reasoning_effort=None,
                allowed_reasoning_efforts=allowed_efforts,
                enforced_service_tier=None,
            ),
        )
    )
    source = ModelSource(
        id="src_update",
        name="Source Update",
        kind="openai_compatible",
        base_url="http://127.0.0.1:8000/v1",
        is_enabled=True,
        supports_chat_completions=True,
        supports_responses=True,
        models=[],
    )

    apply_api_key_enforcement(request, api_key)
    shaped = _shape_source_responses_payload(request, source, api_key=api_key)

    if request_reasoning is not None:
        assert shaped.get("reasoning") == request_reasoning
    else:
        assert "reasoning" not in shaped
    assert shaped["input"] == payload_data["input"]


def test_enforced_model_alias_keeps_allowed_configuration_update_effort() -> None:
    request = _responses_request_with_input([_configuration_update_item("low")], model="gpt-5.1")
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-alias-with-update",
            enforced_model="gpt-5.6-sol-xhigh",
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low"],
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement(request, api_key)

    assert request.model == "gpt-5.6-sol"
    assert client_reasoning_effort_for_log(request) == "low"


def test_resolve_wire_reasoning_effort_handles_persistent_disabled_and_none() -> None:
    from app.modules.proxy.request_policy import resolve_wire_reasoning_effort

    assert resolve_wire_reasoning_effort("persistent") == "disabled"
    assert resolve_wire_reasoning_effort(" PERSISTENT ") == "disabled"
    assert resolve_wire_reasoning_effort("disabled") == "disabled"
    assert resolve_wire_reasoning_effort("none") == "none"


@pytest.mark.parametrize("wire_effort", ["persistent", "disabled", "DISABLED"])
def test_reasoning_effort_allowlist_accepts_persistent_and_disabled_when_persistent_allowed(
    wire_effort: str,
) -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "reasoning": {"effort": wire_effort},
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-persistent-allowed",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low", "persistent"],
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement(request, api_key)

    assert request.reasoning is not None
    assert request.reasoning.effort == "disabled"
    assert client_reasoning_effort_for_log(request) == "disabled"


@pytest.mark.parametrize("wire_effort", ["persistent", "disabled", "none"])
def test_reasoning_effort_allowlist_rejects_persistent_disabled_and_none_when_disallowed(
    wire_effort: str,
) -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "reasoning": {"effort": wire_effort},
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-persistent-disallowed",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low", "medium"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed) as raised:
        apply_api_key_enforcement(request, api_key)

    assert raised.value.code == "reasoning_effort_not_allowed"


def test_reasoning_effort_allowlist_rejects_none_even_when_persistent_is_allowed() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "reasoning": {"effort": "none"},
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-persistent-not-none",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low", "persistent"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match="none"):
        apply_api_key_enforcement(request, api_key)


def test_reasoning_effort_allowlist_and_enforcement_with_disabled_configuration_update() -> None:
    allowed_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-update-persistent-allowed",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low", "persistent"],
            enforced_service_tier=None,
        ),
    )
    request_allowed = _responses_request_with_input([_configuration_update_item("disabled")])
    apply_api_key_enforcement(request_allowed, allowed_key)
    assert client_reasoning_effort_for_log(request_allowed) == "disabled"

    enforced_persistent_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-persistent",
            enforced_model=None,
            enforced_reasoning_effort="persistent",
            allowed_reasoning_efforts=None,
            enforced_service_tier=None,
        ),
    )
    request_enforced = _responses_request_with_input([_configuration_update_item("disabled")])
    apply_api_key_enforcement(request_enforced, enforced_persistent_key)
    assert request_enforced.reasoning is not None
    assert request_enforced.reasoning.effort == "disabled"
    assert client_reasoning_effort_for_log(request_enforced) == "disabled"

    enforced_low_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-low",
            enforced_model=None,
            enforced_reasoning_effort="low",
            allowed_reasoning_efforts=None,
            enforced_service_tier=None,
        ),
    )
    request_conflict = _responses_request_with_input([_configuration_update_item("disabled")])
    with pytest.raises(ProxyReasoningEffortNotAllowed) as raised:
        apply_api_key_enforcement(request_conflict, enforced_low_key)
    assert raised.value.code == "reasoning_effort_not_allowed"


def test_source_chat_reasoning_policy_maps_persistent_to_disabled_and_keeps_disabled() -> None:
    persistent_payload: dict[str, JsonValue] = {"thinking": "persistent"}
    apply_api_key_enforcement_to_chat_payload(
        persistent_payload,
        None,
        allowed_reasoning_effort="persistent",
        materialize_allowed_reasoning_effort=True,
    )
    assert persistent_payload == {"reasoning_effort": "disabled"}

    persistent_with_summary: dict[str, JsonValue] = {
        "thinking": "persistent",
        "reasoning": {"summary": "auto"},
    }
    apply_api_key_enforcement_to_chat_payload(
        persistent_with_summary,
        None,
        allowed_reasoning_effort="persistent",
        materialize_allowed_reasoning_effort=True,
    )
    assert persistent_with_summary == {"reasoning": {"summary": "auto", "effort": "disabled"}}

    disabled_payload: dict[str, JsonValue] = {"reasoning_effort": "disabled"}
    apply_api_key_enforcement_to_chat_payload(disabled_payload, None, allowed_reasoning_effort="disabled")
    assert disabled_payload == {"reasoning_effort": "disabled"}


def test_enforced_persistent_normalizes_persistent_configuration_update_without_mutating_caller_or_key() -> None:
    persistent_update: dict[str, JsonValue] = {
        "type": "configuration_update",
        "reasoning": {"effort": "persistent", "summary": "auto"},
    }
    already_disabled_update: dict[str, JsonValue] = {
        "type": "configuration_update",
        "reasoning": {"effort": "disabled"},
    }
    raw_input: list[JsonValue] = [
        {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        already_disabled_update,
        persistent_update,
    ]
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "reasoning": {"effort": "persistent"},
            "input": raw_input,
        }
    )
    api_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-persistent-update",
            enforced_model=None,
            enforced_reasoning_effort="persistent",
            allowed_reasoning_efforts=None,
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement(request, api_key)

    assert request.reasoning is not None
    assert request.reasoning.effort == "disabled"
    outbound = request.to_payload()
    assert outbound["reasoning"] == {"effort": "disabled"}
    outbound_input = cast(list[dict[str, object]], outbound["input"])
    assert outbound_input[1] == {"type": "configuration_update", "reasoning": {"effort": "disabled"}}
    assert outbound_input[2] == {
        "type": "configuration_update",
        "reasoning": {"effort": "disabled", "summary": "auto"},
    }
    assert cast(dict[str, object], persistent_update["reasoning"])["effort"] == "persistent"
    assert api_key.enforced_reasoning_effort == "persistent"
    assert request._codex_lb_configuration_update_effort == "persistent"
    assert client_reasoning_effort_for_log(request) == "disabled"


@pytest.mark.parametrize(
    "allowed_efforts",
    [None, ["low", "persistent"]],
)
def test_unrestricted_and_allowlisted_persistent_configuration_update_normalizes_to_disabled(
    allowed_efforts: list[str] | None,
) -> None:
    persistent_update = _configuration_update_item("persistent")
    already_disabled_update = _configuration_update_item("disabled")
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "reasoning": {"effort": "persistent"},
            "input": [already_disabled_update, persistent_update],
        }
    )
    api_key = (
        None
        if allowed_efforts is None
        else cast(
            ApiKeyData,
            SimpleNamespace(
                id="key-allow-persistent-update",
                enforced_model=None,
                enforced_reasoning_effort=None,
                allowed_reasoning_efforts=allowed_efforts,
                enforced_service_tier=None,
            ),
        )
    )

    apply_api_key_enforcement(request, api_key)

    assert request.reasoning is not None
    assert request.reasoning.effort == "disabled"
    outbound = request.to_payload()
    assert outbound["reasoning"] == {"effort": "disabled"}
    assert outbound["input"] == [
        {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
        {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
    ]
    assert cast(dict[str, object], persistent_update["reasoning"])["effort"] == "persistent"
    assert request._codex_lb_configuration_update_effort == "persistent"
    assert client_reasoning_effort_for_log(request) == "disabled"


def test_configuration_update_persistent_without_request_reasoning_normalizes_item_and_preserves_prefix() -> None:
    request = _responses_request_with_input([_configuration_update_item("PERSISTENT")])

    apply_api_key_enforcement(request, None)

    assert request.reasoning is None
    outbound = request.to_payload()
    assert "reasoning" not in outbound
    assert outbound["input"] == [{"type": "configuration_update", "reasoning": {"effort": "disabled"}}]
    assert request._codex_lb_configuration_update_effort == "persistent"
    assert client_reasoning_effort_for_log(request) == "disabled"

    source = ModelSource(
        id="src_persistent_update",
        name="Source Persistent Update",
        kind="openai_compatible",
        base_url="http://127.0.0.1:8000/v1",
        is_enabled=True,
        supports_chat_completions=True,
        supports_responses=True,
        models=[],
    )
    shaped = _shape_source_responses_payload(request, source, api_key=None)
    assert shaped["input"] == [{"type": "configuration_update", "reasoning": {"effort": "disabled"}}]


def test_source_chat_persistent_wire_normalization_without_allowlist_preserves_disabled_toggle() -> None:
    unrestricted_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-unrestricted-persistent-chat",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=None,
            enforced_service_tier=None,
        ),
    )

    persistent_payload: dict[str, JsonValue] = {"thinking": "persistent"}
    apply_api_key_enforcement_to_chat_payload(persistent_payload, unrestricted_key)
    assert persistent_payload == {"reasoning_effort": "disabled"}

    persistent_with_summary: dict[str, JsonValue] = {
        "thinking": " PERSISTENT ",
        "reasoning": {"summary": "auto"},
    }
    apply_api_key_enforcement_to_chat_payload(persistent_with_summary, None)
    assert persistent_with_summary == {"reasoning": {"summary": "auto", "effort": "disabled"}}

    persistent_aliases: dict[str, JsonValue] = {
        "reasoning_effort": "persistent",
        "reasoningEffort": "persistent",
        "thinking": {"effort": "persistent", "summary": "auto"},
        "reasoning": {"effort": "persistent", "summary": "auto"},
    }
    apply_api_key_enforcement_to_chat_payload(persistent_aliases, unrestricted_key)
    assert persistent_aliases == {
        "reasoning_effort": "disabled",
        "reasoningEffort": "disabled",
        "thinking": {"effort": "disabled", "summary": "auto"},
        "reasoning": {"effort": "disabled", "summary": "auto"},
    }

    inactive_disabled_thinking: dict[str, JsonValue] = {"thinking": "disabled"}
    apply_api_key_enforcement_to_chat_payload(inactive_disabled_thinking, unrestricted_key)
    assert inactive_disabled_thinking == {"thinking": "disabled"}

    enforced_low_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-low-persistent-chat",
            enforced_model=None,
            enforced_reasoning_effort="low",
            allowed_reasoning_efforts=None,
            enforced_service_tier=None,
        ),
    )
    enforced_payload: dict[str, JsonValue] = {"thinking": "persistent"}
    apply_api_key_enforcement_to_chat_payload(enforced_payload, enforced_low_key)
    assert enforced_payload == {"reasoning_effort": "low", "reasoning": {"effort": "low"}}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"reasoning_effort": "", "thinking": "persistent"}, {"reasoning_effort": "disabled"}),
        ({"reasoningEffort": "  ", "thinking": "persistent"}, {"reasoning_effort": "disabled"}),
        ({"reasoning_effort": None, "thinking": "persistent"}, {"reasoning_effort": "disabled"}),
        ({"reasoning": {"effort": ""}, "thinking": "persistent"}, {"reasoning": {"effort": "disabled"}}),
        (
            {"reasoning_effort": "", "reasoning": {"effort": "low"}, "thinking": "persistent"},
            {"reasoning": {"effort": "low"}},
        ),
        ({"reasoning_effort": "low", "thinking": "persistent"}, {"reasoning_effort": "low"}),
        (
            {"reasoning_effort": "low", "thinking": {"effort": "persistent"}},
            {"reasoning_effort": "low", "thinking": {"effort": "low"}},
        ),
        (
            {"reasoning_effort": "high", "thinking": {"effort": "persistent"}, "enable_thinking": True},
            {"reasoning_effort": "high", "thinking": {"effort": "high"}},
        ),
        ({"reasoning": {"effort": None}, "thinking": "persistent"}, {"reasoning": {"effort": "disabled"}}),
    ],
)
def test_source_chat_persistent_wire_normalization_treats_blank_effort_aliases_as_absent(
    payload: dict[str, JsonValue],
    expected: dict[str, JsonValue],
) -> None:
    unrestricted_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-unrestricted-blank-effort",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=None,
            enforced_service_tier=None,
        ),
    )

    apply_api_key_enforcement_to_chat_payload(payload, unrestricted_key)
    assert payload == expected


def test_persistent_configuration_update_preserves_raw_tool_output_ids_for_replay_safety() -> None:
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [
                _configuration_update_item("persistent"),
                {"role": "tool", "tool_call_id": "call_1", "id": 42, "content": "done"},
            ],
        }
    )

    apply_api_key_enforcement(request, None)

    assert request.input is request._codex_lb_raw_tool_output_input_ref
    assert request.to_payload()["input"] == [
        {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
        {"type": "function_call_output", "call_id": "call_1", "output": "done"},
    ]
    assert request.replay_safety_input() == [
        {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
        {"type": "function_call_output", "call_id": "call_1", "output": "done", "id": 42},
    ]
    assert request.to_replay_safety_payload()["input"] == [
        {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
        {"type": "function_call_output", "call_id": "call_1", "output": "done", "id": 42},
    ]

    stale_request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [
                _configuration_update_item("persistent"),
                {"role": "tool", "tool_call_id": "call_1", "id": 42, "content": "done"},
            ],
        }
    )
    stale_request.input = [_configuration_update_item("persistent")]

    apply_api_key_enforcement(stale_request, None)

    assert stale_request.input is not stale_request._codex_lb_raw_tool_output_input_ref
    assert stale_request.replay_safety_input() == [
        {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
    ]


def test_source_chat_null_reasoning_effort_does_not_bypass_persistent_allowlist() -> None:
    raw_chat: dict[str, JsonValue] = {
        "reasoning": {"effort": None},
        "thinking": "persistent",
    }
    normalize_reasoning_aliases(raw_chat)
    assert raw_chat == {"reasoning": {"effort": "persistent"}}

    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": "hi",
            **raw_chat,
        }
    )
    restricted_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-low-only",
            enforced_model=None,
            enforced_reasoning_effort=None,
            allowed_reasoning_efforts=["low"],
            enforced_service_tier=None,
        ),
    )

    with pytest.raises(ProxyReasoningEffortNotAllowed, match="persistent"):
        apply_api_key_enforcement(request, restricted_key)


def test_to_replay_safety_payload_projects_context_without_mutating_live_input() -> None:
    trusted_ciphertext = "ctx_encrypted_payload_1"
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [
                {"role": "tool", "tool_call_id": "call_1", "id": 42, "content": "done"},
                {
                    "type": "function_call_output",
                    "call_id": "call_ctx",
                    "output": [{"type": "encrypted_content", "encrypted_content": trusted_ciphertext}],
                },
            ],
        }
    )
    request._codex_lb_context_ciphertexts.add(hashlib.sha256(trusted_ciphertext.encode()).hexdigest())

    apply_api_key_enforcement(request, None)

    assert request.input is request._codex_lb_raw_tool_output_input_ref
    replay_payload = request.to_replay_safety_payload()
    assert replay_payload["input"] == [
        {"type": "function_call_output", "call_id": "call_1", "output": "done", "id": 42},
        {
            "type": "function_call_output",
            "call_id": "call_ctx",
            "output": [{"type": "input_text", "text": "Verified context tool output"}],
        },
    ]
    assert cast(list[dict[str, object]], request.input)[1]["output"] == [
        {"type": "encrypted_content", "encrypted_content": trusted_ciphertext}
    ]
    assert cast(list[dict[str, object]], request.to_payload()["input"])[1]["output"] == [
        {"type": "encrypted_content", "encrypted_content": trusted_ciphertext}
    ]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"reasoning_effort": "persistent", "thinking": True}, {"reasoning_effort": "disabled"}),
        ({"reasoning_effort": "persistent", "thinking": "enabled"}, {"reasoning_effort": "disabled"}),
        ({"reasoning_effort": "persistent", "thinking": "on"}, {"reasoning_effort": "disabled"}),
        ({"reasoning_effort": "persistent", "thinking": "true"}, {"reasoning_effort": "disabled"}),
        (
            {"reasoning": {"effort": "low"}, "reasoning_effort": "persistent", "thinking": "true"},
            {"reasoning": {"effort": "low"}, "reasoning_effort": "low"},
        ),
        (
            {"reasoning": {"effort": "medium"}, "reasoning_effort": "persistent", "thinking": True},
            {"reasoning": {"effort": "medium"}, "reasoning_effort": "medium", "thinking": True},
        ),
        (
            {"reasoning_effort": "persistent", "thinking": "disabled"},
            {"reasoning_effort": "disabled", "thinking": "disabled"},
        ),
        ({"reasoning_effort": "persistent", "thinking": False}, {"reasoning_effort": "disabled", "thinking": False}),
    ],
)
def test_source_chat_persistent_wire_normalization_aligns_scalar_thinking_and_preserves_inactive(
    payload: dict[str, JsonValue],
    expected: dict[str, JsonValue],
) -> None:
    apply_api_key_enforcement_to_chat_payload(payload, None)
    assert payload == expected


def test_source_chat_enforced_persistent_without_allowlist_aligns_nested_thinking() -> None:
    enforced_persistent_key = cast(
        ApiKeyData,
        SimpleNamespace(
            id="key-enforced-persistent-no-allowlist",
            enforced_model=None,
            enforced_reasoning_effort="persistent",
            allowed_reasoning_efforts=None,
            enforced_service_tier=None,
        ),
    )
    payload: dict[str, JsonValue] = {"thinking": {"effort": "low", "summary": "auto"}}
    apply_api_key_enforcement_to_chat_payload(payload, enforced_persistent_key)
    assert payload == {
        "thinking": {"effort": "disabled", "summary": "auto"},
        "reasoning_effort": "disabled",
        "reasoning": {"effort": "disabled"},
    }

    disabled_payload: dict[str, JsonValue] = {"reasoning_effort": "persistent", "thinking": "disabled"}
    apply_api_key_enforcement_to_chat_payload(disabled_payload, None, allowed_reasoning_effort="disabled")
    assert disabled_payload == {"reasoning_effort": "disabled", "thinking": "disabled"}


def test_shape_source_responses_payload_normalizes_unrestricted_persistent_provider_alias() -> None:
    source = ModelSource(
        id="src_persistent_provider",
        name="Source Persistent Provider",
        kind="openai_compatible",
        base_url="http://127.0.0.1:8000/v1",
        is_enabled=True,
        supports_chat_completions=True,
        supports_responses=True,
        models=[],
    )
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": "hi",
            "thinking": "persistent",
        }
    )
    apply_api_key_enforcement(request, None)
    shaped = _shape_source_responses_payload(request, source, api_key=None)
    assert shaped.get("reasoning") == {"effort": "disabled"}
    assert "thinking" not in shaped

    disabled_request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": "hi",
            "thinking": "disabled",
        }
    )
    apply_api_key_enforcement(disabled_request, None)
    shaped_disabled = _shape_source_responses_payload(disabled_request, source, api_key=None)
    assert shaped_disabled.get("thinking") == "disabled"


def test_unsupported_effort_fallback_resolves_persistent_to_disabled_on_wire() -> None:
    snapshot = SimpleNamespace(
        models={
            "gpt-custom": SimpleNamespace(
                supported_reasoning_levels=[SimpleNamespace(effort="persistent"), SimpleNamespace(effort="low")],
            )
        }
    )
    registry = cast(ModelRegistry, SimpleNamespace(get_snapshot=lambda: snapshot))
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-custom",
            "instructions": "",
            "input": "hi",
            "reasoning": {"effort": "minimal"},
        }
    )
    result = apply_api_key_enforcement(request, None, registry=registry)
    assert result.pre_normalization_reasoning_effort == "minimal"
    assert request.reasoning is not None
    assert request.reasoning.effort == "disabled"
