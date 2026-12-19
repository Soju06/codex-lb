from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Mapping, cast

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from app.core.openai.exceptions import ClientPayloadError
from app.core.openai.requests import (
    _ESTIMATED_CHARS_PER_TOKEN,
    _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS,
    _UNSUPPORTED_UPSTREAM_FIELDS,
    ResponsesCompactRequest,
    ResponsesRequest,
    ResponsesTextControls,
    ResponsesTextFormat,
    _estimated_json_array_item_tokens,
    _estimated_json_tokens,
    _input_image_file_reference,
    _sanitize_input_items,
    _strip_unsupported_fields,
    _trim_compact_input_for_upstream,
    extract_input_file_ids,
    extract_input_image_file_references,
    hosted_computer_screenshot_count,
    hosted_computer_screenshot_note,
)
from app.core.openai.v1_requests import V1ResponsesCompactRequest, V1ResponsesRequest
from app.core.types import JsonValue
from tests.unit.hypothesis_strategies import json_arrays, json_directive_types, json_objects, json_values


def test_responses_requires_instructions():
    with pytest.raises(ValidationError):
        ResponsesRequest.model_validate({"model": "gpt-5.1", "input": []})


def test_responses_requires_input():
    with pytest.raises(ValidationError):
        ResponsesRequest.model_validate({"model": "gpt-5.1", "instructions": "hi"})


def test_store_true_is_coerced_to_false():
    payload = {"model": "gpt-5.1", "instructions": "hi", "input": [], "store": True}
    request = ResponsesRequest.model_validate(payload)
    assert request.store is False


def test_store_omitted_defaults_to_false():
    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    request = ResponsesRequest.model_validate(payload)

    assert request.store is False
    assert request.to_payload()["store"] is False


def test_store_false_is_preserved():
    payload = {"model": "gpt-5.1", "instructions": "hi", "input": [], "store": False}
    request = ResponsesRequest.model_validate(payload)

    assert request.to_payload()["store"] is False


def test_compact_store_true_is_coerced_to_false():
    payload = {"model": "gpt-5.1", "instructions": "hi", "input": [], "store": True}
    request = ResponsesCompactRequest.model_validate(payload)
    assert request.store is False


def test_compact_store_omitted_defaults_to_false():
    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    request = ResponsesCompactRequest.model_validate(payload)

    assert request.store is False
    assert "store" not in request.to_payload()


def test_compact_store_false_is_preserved():
    payload = {"model": "gpt-5.1", "instructions": "hi", "input": [], "store": False}
    request = ResponsesCompactRequest.model_validate(payload)

    assert request.store is False
    assert "store" not in request.to_payload()


def test_compact_client_metadata_is_stripped():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "client_metadata": {"x-codex-installation-id": "client-installation"},
    }
    request = ResponsesCompactRequest.model_validate(payload)

    assert "client_metadata" not in request.to_payload()


def test_known_unsupported_upstream_fields_are_stripped():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "max_output_tokens": 32000,
        "metadata": {"client": "cursor"},
        "prompt_cache_retention": "4h",
        "safety_identifier": "safe_123",
        "temperature": 0.2,
        "top_p": 0.9,
        "truncation": "auto",
        "user": "cursor-user",
        "custom_field": "kept",
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert "max_output_tokens" not in dumped
    assert "metadata" not in dumped
    assert "prompt_cache_retention" not in dumped
    assert "safety_identifier" not in dumped
    assert "temperature" not in dumped
    assert "top_p" not in dumped
    assert "truncation" not in dumped
    assert "user" not in dumped
    assert dumped["custom_field"] == "kept"


@given(json_arrays)
@settings(deadline=None)
def test_sanitize_input_items_is_idempotent_for_json(input_items):
    original = deepcopy(input_items)
    try:
        sanitized = _sanitize_input_items(input_items)
    except ValueError:
        # Tool items without a usable call ID are deliberately rejected.
        return

    assert input_items == original
    assert _sanitize_input_items(deepcopy(sanitized)) == sanitized


@given(
    role=st.sampled_from(["system", "developer"]),
    item_type=json_directive_types,
    extra=json_objects,
)
@settings(deadline=None)
def test_sanitize_input_items_preserves_typed_directives(role, item_type, extra):
    directive = dict(extra)
    directive.update({"role": role, "type": item_type})

    assert _sanitize_input_items([directive]) == [directive]


@given(payload=json_objects.map(lambda value: {key: item for key, item in value.items() if key != "input"}))
@settings(deadline=None)
def test_strip_unsupported_fields_is_idempotent(payload):
    payload = cast(dict[str, JsonValue], payload)
    first = _strip_unsupported_fields(deepcopy(payload))
    second = _strip_unsupported_fields(deepcopy(first))

    assert second == first
    assert _UNSUPPORTED_UPSTREAM_FIELDS.isdisjoint(first)


@given(namespace=json_values)
@settings(deadline=None)
def test_strip_unsupported_fields_namespace_flag_controls_replayed_calls(namespace):
    payload = cast(dict[str, JsonValue], {"input": [{"type": "function_call", "namespace": namespace}]})

    preserved = _strip_unsupported_fields(deepcopy(payload), strip_replayed_tool_call_namespaces=False)
    stripped = _strip_unsupported_fields(deepcopy(payload))

    assert preserved["input"] == payload["input"]
    assert stripped["input"] == [{"type": "function_call"}]


@pytest.mark.parametrize("service_tier", ["priority", "ultrafast"])
def test_responses_preserves_service_tier(service_tier: str):
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "service_tier": service_tier,
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["service_tier"] == service_tier


def test_responses_normalizes_fast_service_tier_to_priority_for_upstream():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "service_tier": "fast",
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.service_tier == "priority"
    dumped = request.to_payload()
    assert dumped["service_tier"] == "priority"


def test_compact_known_unsupported_upstream_fields_are_stripped():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "metadata": {"client": "cursor"},
        "prompt_cache_retention": "4h",
        "safety_identifier": "safe_123",
        "temperature": 0.2,
        "top_p": 0.9,
        "user": "cursor-user",
    }
    request = ResponsesCompactRequest.model_validate(payload)

    dumped = request.to_payload()
    assert "metadata" not in dumped
    assert "prompt_cache_retention" not in dumped
    assert "safety_identifier" not in dumped
    assert "temperature" not in dumped
    assert "top_p" not in dumped
    assert "user" not in dumped


def test_compact_normalizes_fast_service_tier_to_priority_for_upstream():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "service_tier": "fast",
    }
    request = ResponsesCompactRequest.model_validate(payload)

    assert request.service_tier == "priority"
    dumped = request.to_payload()
    assert dumped["service_tier"] == "priority"


def test_openai_prompt_cache_aliases_are_normalized():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "promptCacheKey": "thread_123",
        "promptCacheRetention": "4h",
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["prompt_cache_key"] == "thread_123"
    assert "prompt_cache_retention" not in dumped
    assert "promptCacheKey" not in dumped
    assert "promptCacheRetention" not in dumped


def test_dashboard_default_prompt_cache_affinity_ttl_is_1800():
    # The affinity TTL is a dashboard runtime setting; the column default is
    # what a freshly created settings row carries (no env seed).
    from app.db.models import DashboardSettings

    column = DashboardSettings.__table__.c.openai_cache_affinity_max_age_seconds

    assert column.default is not None
    assert column.default.arg == 1800


def test_responses_to_payload_preserves_tool_order_and_object_keys():
    # Wire payload byte-preservation (issue #1184): the client's tool array
    # order and per-object key order must reach upstream untouched. The
    # previously asserted wire canonicalization is now cache-affinity-only.
    client_tools: list[JsonValue] = [
        {
            "type": "function",
            "name": "zeta",
            "parameters": {"required": [], "type": "object", "properties": {}},
            "description": "later",
        },
        {
            "description": "first",
            "parameters": {"properties": {}, "required": [], "type": "object"},
            "type": "function",
            "name": "alpha",
        },
    ]
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": [],
            "tools": client_tools,
        }
    )

    dumped = request.to_payload()
    assert json.dumps(dumped["tools"], ensure_ascii=True, separators=(",", ":")) == json.dumps(
        client_tools, ensure_ascii=True, separators=(",", ":")
    )


def test_responses_to_payload_omits_unset_tools():
    # Codex Responses-Lite clients omit top-level ``tools`` entirely; the
    # proxy must not synthesize ``"tools": []`` from the model default
    # (issue #1184).
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6",
            "instructions": "",
            "input": [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [{"type": "custom", "name": "shell"}],
                },
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            ],
            "stream": True,
        }
    )

    assert "tools" not in request.to_payload()


def test_responses_to_payload_omits_unset_tool_choice_and_parallel_tool_calls():
    # Sibling-field audit for issue #1184: ``tool_choice`` and
    # ``parallel_tool_calls`` default to ``None`` and are dropped by
    # ``model_dump(exclude_none=True)`` when the client omits them, while
    # explicit values (including ``false``) keep forwarding.
    unset = ResponsesRequest.model_validate({"model": "gpt-5.6", "instructions": "hi", "input": []})
    explicit = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6",
            "instructions": "hi",
            "input": [],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
        }
    )

    unset_payload = unset.to_payload()
    explicit_payload = explicit.to_payload()

    assert "tool_choice" not in unset_payload
    assert "parallel_tool_calls" not in unset_payload
    assert explicit_payload["tool_choice"] == "auto"
    assert explicit_payload["parallel_tool_calls"] is False


def test_responses_to_payload_preserves_explicit_empty_tools():
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": [],
            "tools": [],
        }
    )

    assert request.to_payload()["tools"] == []


def test_responses_to_payload_preserves_reserved_namespace_tool_byte_identical():
    # gpt-5.6 ``multi_agent_version: v2`` reserved collaboration tool shape
    # (codex-rs rust-v0.144.1): namespace-typed entry with nested function
    # entries, unknown keys (``encrypted``), non-alphabetical ``required``
    # array order, leading whitespace in descriptions, and ``strict: false``.
    reserved_namespace_tool: JsonValue = {
        "type": "namespace",
        "name": "collaboration",
        "description": "Tools for spawning and managing sub-agents.",
        "tools": [
            {
                "type": "function",
                "name": "spawn_agent",
                "strict": False,
                "description": "\n        \n        Spawn a sub-agent for the given task.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "message": {"type": "string", "encrypted": True},
                        "task_name": {"type": "string"},
                    },
                    "required": ["task_name", "message"],
                    "additionalProperties": False,
                },
            }
        ],
    }
    client_tools: list[JsonValue] = [reserved_namespace_tool]
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6",
            "instructions": "hi",
            "input": [],
            "tools": client_tools,
        }
    )

    dumped = request.to_payload()
    assert json.dumps(dumped["tools"], ensure_ascii=True, separators=(",", ":")) == json.dumps(
        client_tools, ensure_ascii=True, separators=(",", ":")
    )


def test_canonicalized_tools_is_order_insensitive_and_non_mutating():
    from app.core.openai.requests import canonicalized_tools

    tools_one: list[JsonValue] = [
        {"type": "function", "name": "zeta", "parameters": {"required": ["b", "a"], "type": "object"}},
        {"name": "alpha", "type": "function"},
    ]
    tools_two: list[JsonValue] = [
        {"type": "function", "name": "alpha"},
        {"parameters": {"type": "object", "required": ["b", "a"]}, "type": "function", "name": "zeta"},
    ]
    snapshot = json.dumps(tools_one, ensure_ascii=True, separators=(",", ":"))

    canonical_one = json.dumps(canonicalized_tools(tools_one), sort_keys=True, separators=(",", ":"))
    canonical_two = json.dumps(canonicalized_tools(tools_two), sort_keys=True, separators=(",", ":"))

    assert canonical_one == canonical_two
    # Array values (e.g. ``required``) must never be reordered.
    assert '"required": ["b", "a"]' in json.dumps(canonicalized_tools(tools_one))
    # The input list is left untouched.
    assert json.dumps(tools_one, ensure_ascii=True, separators=(",", ":")) == snapshot


def test_v1_responses_to_responses_request_propagates_unset_tools():
    request = V1ResponsesRequest.model_validate(
        {"model": "gpt-5.6", "input": [{"type": "message", "role": "user", "content": "hi"}]}
    )

    converted = request.to_responses_request()

    assert "tools" not in converted.model_fields_set
    assert "tools" not in converted.to_payload()


def test_v1_responses_to_responses_request_preserves_explicit_empty_tools():
    request = V1ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6",
            "input": [{"type": "message", "role": "user", "content": "hi"}],
            "tools": [],
        }
    )

    converted = request.to_responses_request()

    assert converted.to_payload()["tools"] == []


def test_openai_compatible_reasoning_aliases_are_normalized():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "reasoningEffort": "high",
        "reasoningSummary": "auto",
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["reasoning"] == {"effort": "high", "summary": "auto"}
    assert "reasoningEffort" not in dumped
    assert "reasoningSummary" not in dumped


@pytest.mark.parametrize("request_type", [ResponsesRequest, ResponsesCompactRequest])
@pytest.mark.parametrize("alias", ["reasoningEffort", "reasoning_effort", "thinking"])
def test_reasoning_aliases_are_preserved_until_wire_serialization(request_type, alias):
    request = request_type.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "hi",
            "input": [],
            alias: "ultra",
        }
    )

    assert request.reasoning is None
    assert (request.model_extra or {})[alias] == "ultra"
    dumped = request.to_payload()
    assert dumped["reasoning"] == {"effort": "ultra"}
    assert alias not in dumped


def test_source_forwarding_preserves_provider_thinking_object():
    thinking = {"type": "enabled", "budget": 4096, "budget_tokens": 2048, "vendor_hint": "keep"}
    request = ResponsesRequest.model_validate(
        {
            "model": "source-model",
            "instructions": "hi",
            "input": [],
            "thinking": thinking,
        }
    )

    forwarded = request.model_dump_for_forwarding()
    assert forwarded["thinking"] == thinking
    assert "reasoning" not in forwarded


def test_provider_thinking_aliases_are_normalized():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "thinking": {"type": "enabled", "budget_tokens": 2048},
        "enable_thinking": True,
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["reasoning"] == {"effort": "medium"}
    assert "thinking" not in dumped
    assert "enable_thinking" not in dumped


def test_provider_thinking_string_alias_accepts_catalog_advertised_efforts():
    # GPT-5.6 catalog entries advertise ``max`` and ``ultra``
    # (codex-rs/models-manager/models.json at rust-v0.144.1); the string-form
    # thinking alias must accept every catalog-advertised effort.
    for effort in ("minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"):
        payload = {
            "model": "gpt-5.6-sol",
            "instructions": "hi",
            "input": [],
            "thinking": effort,
        }
        request = ResponsesRequest.model_validate(payload)

        dumped = request.to_payload()
        assert dumped["reasoning"] == {"effort": effort}
        assert "thinking" not in dumped


@pytest.mark.parametrize(
    "alias_payload",
    [
        {"reasoningEffort": "disabled"},
        {"reasoning_effort": "disabled"},
        {"thinking": {"effort": "disabled"}},
    ],
)
def test_reasoning_alias_fields_preserve_wire_disabled_value(alias_payload: dict[str, JsonValue]):
    payload: dict[str, JsonValue] = {
        "model": "gpt-5.6-sol",
        "instructions": "hi",
        "input": [],
        **alias_payload,
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["reasoning"] == {"effort": "disabled"}


def test_disabled_thinking_string_remains_inactive_beside_enable_thinking():
    payload: dict[str, JsonValue] = {
        "model": "gpt-5.6-sol",
        "instructions": "hi",
        "input": [],
        "thinking": "disabled",
        "enable_thinking": True,
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["reasoning"] == {"effort": "medium"}


def test_explicit_reasoning_wins_over_provider_thinking_aliases():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "reasoning": {"effort": "high"},
        "thinking": {"type": "enabled"},
        "enable_thinking": True,
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["reasoning"] == {"effort": "high"}
    assert "thinking" not in dumped
    assert "enable_thinking" not in dumped


def test_openai_compatible_text_verbosity_alias_is_normalized():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "textVerbosity": "low",
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["text"] == {"verbosity": "low"}
    assert "textVerbosity" not in dumped


def test_openai_compatible_top_level_verbosity_is_normalized():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "verbosity": "medium",
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["text"] == {"verbosity": "medium"}
    assert "verbosity" not in dumped


@pytest.mark.parametrize("service_tier", ["priority", "ultrafast"])
def test_v1_responses_preserves_service_tier(service_tier: str):
    payload = {
        "model": "gpt-5.1",
        "input": "hello",
        "service_tier": service_tier,
    }
    request = V1ResponsesRequest.model_validate(payload).to_responses_request()

    dumped = request.to_payload()
    assert dumped["service_tier"] == service_tier


def test_v1_responses_normalizes_fast_service_tier_to_priority_for_upstream():
    payload = {
        "model": "gpt-5.1",
        "input": "hello",
        "service_tier": "fast",
    }
    request = V1ResponsesRequest.model_validate(payload).to_responses_request()

    assert request.service_tier == "priority"
    dumped = request.to_payload()
    assert dumped["service_tier"] == "priority"


def test_interleaved_reasoning_fields_are_sanitized_from_input():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [
            {
                "role": "user",
                "reasoning_content": "hidden",
                "tool_calls": [{"id": "call_1"}],
                "function_call": {"name": "noop", "arguments": "{}"},
                "content": [
                    {"type": "input_text", "text": "hello"},
                    {"type": "reasoning", "reasoning_content": "drop"},
                    {"type": "input_text", "text": "world", "reasoning_details": {"tokens": 1}},
                ],
            }
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["input"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "hello"},
                {"type": "input_text", "text": "world"},
            ],
        }
    ]


def test_interleaved_reasoning_sanitization_preserves_top_level_reasoning():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "reasoning": {"effort": "high", "summary": "auto"},
        "input": [
            {
                "role": "user",
                "reasoning_details": {"tokens": 2},
                "content": [{"type": "input_text", "text": "hello", "reasoning_content": "drop"}],
            }
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["reasoning"] == {"effort": "high", "summary": "auto"}
    assert dumped["input"] == [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}]


def test_interleaved_reasoning_sanitization_preserves_nested_function_call_arguments():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "lookup",
                "arguments": {
                    "tool_calls": [{"id": "nested_1"}],
                    "function_call": {"name": "nested_fn"},
                    "reasoning_details": {"tokens": 3},
                },
            }
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    dumped = request.to_payload()
    assert dumped["input"] == payload["input"]


def test_responses_accepts_string_input():
    payload = {"model": "gpt-5.1", "instructions": "hi", "input": "hello"}
    request = ResponsesRequest.model_validate(payload)

    assert request.input == [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}]


@pytest.mark.parametrize(
    ("tool_type", "expected"),
    [
        ("web_search", "web_search"),
        ("web_search_preview", "web_search"),
    ],
)
def test_responses_accepts_builtin_tools(tool_type, expected):
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "tools": [{"type": tool_type}],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.tools == [{"type": expected}]


@pytest.mark.parametrize(
    "tool_payload",
    [
        {"type": "image_generation"},
        {
            "type": "computer_use_preview",
            "display_width": 1024,
            "display_height": 768,
            "environment": "browser",
        },
        {"type": "computer_use", "display_width": 1024, "display_height": 768, "environment": "browser"},
        {"type": "file_search", "vector_store_ids": ["vs_dummy"]},
        {"type": "code_interpreter", "container": {"type": "auto"}},
    ],
)
def test_responses_accepts_builtin_tool_passthrough(tool_payload):
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "tools": [tool_payload],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.tools == [tool_payload]


@pytest.mark.parametrize("tool_choice", [{"type": "web_search"}, {"type": "web_search_preview"}])
def test_responses_normalizes_tool_choice_web_search_preview(tool_choice):
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "tool_choice": tool_choice,
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.tool_choice == {"type": "web_search"}


def test_responses_rejects_invalid_include_value():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "include": ["message.output_text.logprobs", "bad.include.value"],
    }
    with pytest.raises(ValueError, match="Unsupported include value"):
        ResponsesRequest.model_validate(payload)


def test_responses_accepts_known_include_values():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "include": ["reasoning.encrypted_content", "web_search_call.action.sources"],
    }
    request = ResponsesRequest.model_validate(payload)
    assert request.include == ["reasoning.encrypted_content", "web_search_call.action.sources"]


@pytest.mark.parametrize("request_class", [ResponsesRequest, V1ResponsesRequest])
@pytest.mark.parametrize(
    "include",
    [
        ["reasoning.encrypted_content"],
        ["output.encrypted_content"],
        ["reasoning.encrypted_content", "output.encrypted_content"],
    ],
)
def test_responses_accepts_encrypted_output_include(
    request_class: type[ResponsesRequest] | type[V1ResponsesRequest], include: list[str]
) -> None:
    request = request_class.model_validate({"model": "gpt-5.1", "instructions": "hi", "input": [], "include": include})
    native_request = request.to_responses_request() if isinstance(request, V1ResponsesRequest) else request
    assert native_request.to_payload()["include"] == include


@pytest.mark.parametrize("request_class", [ResponsesRequest, V1ResponsesRequest])
def test_responses_rejects_unknown_include_with_encrypted_output(
    request_class: type[ResponsesRequest] | type[V1ResponsesRequest],
) -> None:
    with pytest.raises(ValidationError, match=r"Unsupported include value: output\.unsupported"):
        request = request_class.model_validate(
            {
                "model": "gpt-5.1",
                "instructions": "hi",
                "input": [],
                "include": ["output.encrypted_content", "output.unsupported"],
            }
        )
        if isinstance(request, V1ResponsesRequest):
            request.to_responses_request()


def test_responses_accepts_previous_response_id_without_conversation():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "previous_response_id": "  resp_1  ",
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.previous_response_id == "resp_1"
    assert request.to_payload()["previous_response_id"] == "resp_1"


def test_responses_rejects_conversation_previous_response_id():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "conversation": "conv_1",
        "previous_response_id": "resp_1",
    }
    with pytest.raises(ValueError, match="either 'conversation' or 'previous_response_id'"):
        ResponsesRequest.model_validate(payload)


def test_v1_messages_convert_to_responses_input():
    payload = {
        "model": "gpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
    }
    request = V1ResponsesRequest.model_validate(payload).to_responses_request()

    assert request.instructions == ""
    assert request.input == [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}]


def test_v1_system_message_moves_to_instructions():
    payload = {
        "model": "gpt-5.1",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
        ],
    }
    request = V1ResponsesRequest.model_validate(payload).to_responses_request()

    assert request.instructions == "sys"
    assert request.input == [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}]


def test_responses_input_system_message_moves_to_instructions():
    payload = {
        "model": "gpt-5.1",
        "instructions": "primary",
        "input": [
            {"type": "message", "role": "system", "content": [{"type": "input_text", "text": "sys"}]},
            {"type": "message", "role": "developer", "content": "dev"},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.instructions == "primary\nsys"
    assert request.input == [
        {"type": "message", "role": "developer", "content": "dev"},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    ]


_JSON_OBJECT_TEXT: JsonValue = {"format": {"type": "json_object"}}


def test_responses_json_object_keeps_json_instruction_in_input_as_developer():
    payload = {
        "model": "gpt-5.1",
        "instructions": "primary",
        "input": [
            {"type": "message", "role": "system", "content": [{"type": "input_text", "text": "Answer in JSON."}]},
            {"type": "message", "role": "system", "content": "Be brief."},
            {"type": "message", "role": "developer", "content": "Keep formatting strict."},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ],
        "text": _JSON_OBJECT_TEXT,
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.instructions == "primary\nBe brief."
    assert request.input == [
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Answer in JSON."}]},
        {"type": "message", "role": "developer", "content": "Keep formatting strict."},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    ]


def test_responses_json_object_developer_json_instruction_stays_in_place():
    developer: JsonValue = {"role": "developer", "content": "Reply with a JSON object."}
    user: JsonValue = {"role": "user", "content": "hi"}
    payload = {"model": "gpt-5.1", "input": [developer, user], "text": _JSON_OBJECT_TEXT}
    request = ResponsesRequest.model_validate(payload)

    assert request.instructions == ""
    assert request.input == [developer, user]
    assert ResponsesRequest.model_validate(request.to_payload()).to_payload() == request.to_payload()


def test_responses_json_object_input_is_the_same_on_every_turn():
    """The kept instruction does not depend on later user turns, so the input
    prefix, and with it the prompt cache, stays the same as the thread grows."""
    system: JsonValue = {"role": "system", "content": "Answer in JSON."}
    first_turn = ResponsesRequest.model_validate(
        {"model": "gpt-5.1", "input": [system, {"role": "user", "content": "Say hello."}], "text": _JSON_OBJECT_TEXT}
    )
    later_turn = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.1",
            "input": [
                system,
                {"role": "user", "content": "Say hello."},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "{}"}]},
                {"role": "user", "content": "add a date field to that json"},
            ],
            "text": _JSON_OBJECT_TEXT,
        }
    )

    assert isinstance(first_turn.input, list) and isinstance(later_turn.input, list)
    assert later_turn.input[: len(first_turn.input)] == first_turn.input
    assert later_turn.instructions == first_turn.instructions == ""


def test_responses_json_object_reads_typed_text_controls():
    request = ResponsesRequest(
        model="gpt-5.1",
        instructions="",
        input=[{"role": "system", "content": "Answer in JSON."}, {"role": "user", "content": "hi"}],
        text=ResponsesTextControls(format=ResponsesTextFormat(type="json_object")),
    )

    assert request.input == [{"role": "developer", "content": "Answer in JSON."}, {"role": "user", "content": "hi"}]


@pytest.mark.parametrize("text_format", [None, {"format": {"type": "text"}}])
def test_responses_json_mention_without_json_object_format_is_hoisted(text_format):
    payload: dict[str, JsonValue] = {
        "model": "gpt-5.1",
        "input": [{"role": "system", "content": "Answer in JSON."}, {"role": "user", "content": "hi"}],
    }
    if text_format is not None:
        payload["text"] = text_format
    request = ResponsesRequest.model_validate(payload)

    assert request.instructions == "Answer in JSON."
    assert request.input == [{"role": "user", "content": "hi"}]


def test_responses_compact_json_instruction_is_hoisted():
    request = ResponsesCompactRequest.model_validate(
        {
            "model": "gpt-5.1",
            "instructions": "",
            "input": [{"role": "system", "content": "Answer in JSON."}, {"role": "user", "content": "hi"}],
            "text": _JSON_OBJECT_TEXT,
        }
    )

    assert request.instructions == "Answer in JSON."
    assert request.input == [{"role": "user", "content": "hi"}]
    assert "text" not in request.to_payload()


def test_responses_json_object_lite_input_is_unchanged():
    additional_tools: JsonValue = {"type": "additional_tools", "role": "developer", "tools": []}
    developer_instructions: JsonValue = {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": "Answer in JSON."}],
    }
    user_message: JsonValue = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [additional_tools, developer_instructions, user_message],
        "text": _JSON_OBJECT_TEXT,
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.input == [additional_tools, developer_instructions, user_message]


@pytest.mark.parametrize("request_type", [ResponsesRequest, ResponsesCompactRequest])
def test_responses_input_additional_tools_item_is_preserved(request_type):
    additional_tools = {
        "type": "additional_tools",
        "role": "developer",
        "tools": [
            {
                "type": "custom",
                "name": "shell",
                "description": "Run shell commands",
                "format": {"type": "grammar", "syntax": "lark"},
            }
        ],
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
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            additional_tools,
            {"type": "message", "role": "developer", "content": "dev"},
            custom_tool_call,
            custom_tool_output,
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "inspect"}]},
        ],
    }

    request = request_type.model_validate(payload)

    assert request.instructions == ""
    assert request.input == [
        additional_tools,
        {"type": "message", "role": "developer", "content": "dev"},
        custom_tool_call,
        custom_tool_output,
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "inspect"}]},
    ]
    assert request.to_payload()["input"] == request.input


@pytest.mark.parametrize("request_type", [ResponsesRequest, ResponsesCompactRequest])
def test_responses_input_non_message_system_and_developer_items_are_preserved(request_type):
    developer_directive = {
        "type": "future_directive",
        "role": "developer",
        "directive": {"mode": "strict", "budget": 3},
    }
    system_directive = {
        "type": "future_directive",
        "role": "system",
        "directive": {"mode": "audit"},
    }
    developer_message = {"type": "message", "role": "developer", "content": "dev"}
    payload = {
        "model": "gpt-5.1",
        "input": [
            developer_directive,
            developer_message,
            {"type": "message", "role": "system", "content": "sys"},
            system_directive,
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ],
    }

    request = request_type.model_validate(payload)

    assert request.instructions == "sys"
    assert request.input == [
        developer_directive,
        developer_message,
        system_directive,
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    ]
    assert request.to_payload()["input"] == request.input


@pytest.mark.parametrize("request_type", [ResponsesRequest, ResponsesCompactRequest])
def test_responses_input_preserved_directive_keeps_reasoning_and_tool_call_keys(request_type):
    developer_directive = {
        "type": "future_directive",
        "role": "developer",
        "reasoning_content": "directive-level reasoning",
        "reasoning_details": [{"type": "spec", "detail": "keep me"}],
        "tool_calls": [{"id": "call_1", "name": "future_tool"}],
        "function_call": {"name": "future_tool", "arguments": "{}"},
        "content": [{"type": "reasoning", "text": "also keep me"}],
    }
    payload = {
        "model": "gpt-5.1",
        "instructions": "primary",
        "input": [
            developer_directive,
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ],
    }

    request = request_type.model_validate(payload)

    assert request.input == [
        developer_directive,
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    ]
    assert request.to_payload()["input"] == request.input


@pytest.mark.parametrize("request_type", [ResponsesRequest, ResponsesCompactRequest])
def test_responses_input_directive_only_request_defaults_instructions(request_type):
    developer_directive = {
        "type": "future_directive",
        "role": "developer",
        "directive": {"mode": "strict", "budget": 3},
    }
    payload = {
        "model": "gpt-5.1",
        "input": [
            developer_directive,
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ],
    }

    request = request_type.model_validate(payload)

    assert request.instructions == ""
    assert request.input == [
        developer_directive,
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    ]
    assert request.to_payload()["input"] == request.input


def test_responses_input_system_message_keeps_user_text_parts():
    payload = {
        "model": "gpt-5.1",
        "instructions": "primary",
        "input": [
            {
                "type": "message",
                "role": "system",
                "content": [{"type": "input_text", "text": "sys"}],
            },
            {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "hello"},
                    {"type": "input_file", "file_id": "file_123"},
                ],
            },
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.instructions == "primary\nsys"
    assert request.input == [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "hello"},
                {"type": "input_file", "file_id": "file_123"},
            ],
        }
    ]


def test_responses_input_system_message_preserves_non_text_parts():
    payload = {
        "model": "gpt-5.1",
        "instructions": "primary",
        "input": [
            {
                "type": "message",
                "role": "system",
                "content": [
                    {"type": "input_text", "text": "sys"},
                    {"type": "input_file", "file_id": "file_123"},
                    {"type": "input_image", "image_url": "sediment://file_456"},
                ],
            },
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.instructions == "primary\nsys"
    assert request.input == [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_file", "file_id": "file_123"},
                {"type": "input_image", "image_url": "sediment://file_456"},
            ],
        },
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    ]
    assert extract_input_file_ids(request.input) == {"file_123", "file_456"}
    assert [ref.file_id for ref in extract_input_image_file_references(request.input)] == ["file_456"]


def test_responses_input_developer_message_preserves_single_non_text_part():
    payload = {
        "model": "gpt-5.1",
        "instructions": "primary",
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": {"type": "input_file", "file_id": "file_123"},
            }
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.instructions == "primary"
    assert request.input == [
        {
            "type": "message",
            "role": "developer",
            "content": {"type": "input_file", "file_id": "file_123"},
        }
    ]
    assert extract_input_file_ids(request.input) == {"file_123"}


@pytest.mark.parametrize("request_type", [ResponsesRequest, ResponsesCompactRequest])
@pytest.mark.parametrize("instructions", ["primary", "", None])
@pytest.mark.parametrize("previous_response_id", [None, "resp_prev_1"])
def test_responses_input_developer_message_stays_in_input(
    request_type,
    instructions: str | None,
    previous_response_id: str | None,
):
    """Developer messages must stay in input across prewarms and chained turns (#2563)."""
    developer_message: JsonValue = {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": "AGENTS.md instructions"}],
    }
    typeless_developer: JsonValue = {"role": "developer", "content": "skill context"}
    user_message: JsonValue = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    payload: dict[str, JsonValue] = {
        "model": "gpt-5.4",
        "input": [developer_message, typeless_developer, user_message],
    }
    if instructions is not None:
        payload["instructions"] = instructions
    if previous_response_id is not None and request_type is ResponsesRequest:
        payload["previous_response_id"] = previous_response_id

    request = request_type.model_validate(payload)

    expected_instructions = instructions if instructions is not None else ""
    assert request.instructions == expected_instructions
    assert request.input == [developer_message, typeless_developer, user_message]
    dumped = request.to_payload()
    assert dumped["instructions"] == expected_instructions
    assert dumped["input"] == [developer_message, typeless_developer, user_message]
    if request_type is ResponsesRequest:
        assert request._codex_lb_hoisted_instruction_positions == ()


def test_responses_input_developer_message_sanitizes_interleaved_fields_and_tracks_system_hoist_positions():
    """Retained developer message items still undergo input sanitization and anchor system hoist indices."""
    payload: dict[str, JsonValue] = {
        "model": "gpt-5.4",
        "instructions": "primary",
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "dev rule"}],
                "reasoning_content": "strip me",
                "tool_calls": [{"id": "call_1"}],
            },
            {"role": "system", "content": "sys rule"},
            {"role": "user", "content": "hi"},
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.instructions == "primary\nsys rule"
    assert request.input == [
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": "dev rule"}],
        },
        {"role": "user", "content": "hi"},
    ]
    assert request._codex_lb_hoisted_instruction_positions == (1,)


def test_responses_compact_input_system_message_moves_to_instructions():
    payload = {
        "model": "gpt-5.1",
        "instructions": "primary",
        "input": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "compact me"},
        ],
    }
    request = ResponsesCompactRequest.model_validate(payload)

    assert request.instructions == "primary\nsys"
    assert request.input == [{"role": "user", "content": "compact me"}]


def test_responses_compact_to_payload_strips_late_system_message():
    request = ResponsesCompactRequest.model_validate(
        {
            "model": "gpt-5.1",
            "instructions": "primary",
            "input": [{"role": "user", "content": "compact me"}],
        }
    )
    request.input = [
        {"role": "system", "content": "late sys"},
        {"role": "user", "content": "compact me"},
    ]

    dumped = request.to_payload()

    assert dumped["instructions"] == "primary\nlate sys"
    assert dumped["input"] == [{"role": "user", "content": "compact me"}]


def test_v1_instructions_merge():
    payload = {
        "model": "gpt-5.1",
        "instructions": "primary",
        "messages": [{"role": "developer", "content": "secondary"}],
    }
    request = V1ResponsesRequest.model_validate(payload).to_responses_request()

    assert request.instructions == "primary\nsecondary"


def test_v1_messages_and_input_conflict():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [{"role": "user", "content": "hi"}],
        "messages": [{"role": "user", "content": "hi"}],
    }
    with pytest.raises(ValueError, match="either 'input' or 'messages'"):
        V1ResponsesRequest.model_validate(payload)


def test_v1_input_string_passthrough():
    payload = {"model": "gpt-5.1", "input": "hello"}
    request = V1ResponsesRequest.model_validate(payload).to_responses_request()

    assert request.input == [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}]


@pytest.mark.parametrize(
    "tool_payload",
    [
        {"type": "image_generation"},
        {
            "type": "computer_use_preview",
            "display_width": 1024,
            "display_height": 768,
            "environment": "browser",
        },
        {"type": "computer_use", "display_width": 1024, "display_height": 768, "environment": "browser"},
        {"type": "file_search", "vector_store_ids": ["vs_dummy"]},
        {"type": "code_interpreter", "container": {"type": "auto"}},
    ],
)
def test_v1_responses_accepts_builtin_tools(tool_payload):
    payload = {"model": "gpt-5.1", "input": [], "tools": [tool_payload]}
    request = V1ResponsesRequest.model_validate(payload).to_responses_request()

    assert request.tools == [tool_payload]


def test_compact_strips_tool_fields():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "tools": [{"type": "image_generation"}],
        "tool_choice": {"type": "image_generation"},
        "parallel_tool_calls": True,
        "text": {"verbosity": "low"},
    }
    request = ResponsesCompactRequest.model_validate(payload)

    dumped = request.to_payload()
    assert "tools" not in dumped
    assert "tool_choice" not in dumped
    assert dumped["parallel_tool_calls"] is False
    assert "text" not in dumped


def test_responses_strips_poisoned_local_compact_fallback_items():
    poisoned_message = {
        "type": "message",
        "role": "assistant",
        "content": [
            {
                "type": "output_text",
                "text": "Local compact fallback preserved the latest encrypted reasoning state.",
            }
        ],
    }
    poisoned_compaction = {"type": "compaction", "encrypted_content": "bad-local-summary"}
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [
            {"role": "user", "content": "before"},
            poisoned_message,
            poisoned_compaction,
            {"role": "user", "content": "after"},
        ],
    }

    request = ResponsesRequest.model_validate(payload)

    assert request.to_payload()["input"] == [
        {"role": "user", "content": "before"},
        {"role": "user", "content": "after"},
    ]


def test_compact_strips_poisoned_local_compact_fallback_items():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [
            {
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": "Local compact fallback preserved the latest encrypted reasoning state.",
                    }
                ],
            },
            {"type": "compaction", "encrypted_content": "bad-local-summary"},
            {"role": "user", "content": "continue"},
        ],
    }

    request = ResponsesCompactRequest.model_validate(payload)

    assert request.to_payload()["input"] == [{"role": "user", "content": "continue"}]


def test_compact_does_not_trim_many_small_input_items_for_upstream():
    input_items = [{"role": "user", "content": f"item {idx}"} for idx in range(356)]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert dumped_input == input_items


def test_compact_many_small_items_include_array_wire_framing_in_budget():
    input_items = [{"role": "user", "content": ""} for _ in range(14_285)]

    dumped_input = ResponsesCompactRequest.model_validate(
        {
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": input_items,
        }
    ).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert len(dumped_input) < len(input_items)
    wire_bytes = len(json.dumps(dumped_input, ensure_ascii=True, sort_keys=True).encode("utf-8"))
    assert wire_bytes <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS * _ESTIMATED_CHARS_PER_TOKEN


@given(input_items=json_arrays)
@settings(max_examples=30, deadline=None)
def test_compact_trim_leaves_budget_fitting_json_unchanged(input_items):
    if _estimated_json_tokens(input_items) > _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS:
        return

    payload = cast(dict[str, JsonValue], {"input": deepcopy(input_items)})
    original = deepcopy(payload["input"])

    _trim_compact_input_for_upstream(payload)

    assert payload["input"] == original


@given(size=st.integers(min_value=400_000, max_value=500_000))
@settings(max_examples=8, deadline=None)
def test_compact_trim_keeps_budget_order_and_is_stable(size):
    input_items = [
        {"id": "head", "role": "user", "content": "head"},
        {"id": "middle", "role": "assistant", "content": "x" * size},
        {"id": "latest", "role": "user", "content": "latest"},
    ]
    payload = cast(dict[str, JsonValue], {"input": input_items})

    _trim_compact_input_for_upstream(payload)
    trimmed_input = cast(list[JsonValue], deepcopy(payload["input"]))

    assert _estimated_json_tokens(trimmed_input) <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS
    retained_ids = [item["id"] for item in trimmed_input if isinstance(item, dict) and isinstance(item.get("id"), str)]
    assert retained_ids == ["head", "latest"]

    _trim_compact_input_for_upstream(payload)
    assert payload["input"] == trimmed_input


@given(size=st.integers(min_value=400_000, max_value=500_000))
@settings(max_examples=8, deadline=None)
def test_compact_trim_marker_accounts_for_omitted_middle_item(size):
    input_items = [
        {"id": "head", "role": "user", "content": "head"},
        {"id": "middle", "role": "assistant", "content": "x" * size},
        {"id": "latest", "role": "user", "content": "latest"},
    ]
    payload = cast(dict[str, JsonValue], {"input": input_items})

    _trim_compact_input_for_upstream(payload)
    trimmed_input = cast(list[JsonValue], payload["input"])

    marker = next(
        item
        for item in trimmed_input
        if isinstance(item, dict) and "[compact trim] Omitted " in str(item.get("content"))
    )
    marker_text = str(marker["content"])
    match = re.search(r"Omitted (\d+) input items \(~(\d+) estimated tokens\)", marker_text)

    assert match is not None
    assert match.groups() == ("1", str(_estimated_json_array_item_tokens(cast(JsonValue, input_items[1]))))


@given(
    pair=st.sampled_from(
        [
            ("function_call", "function_call_output"),
            ("custom_tool_call", "custom_tool_call_output"),
            ("apply_patch_call", "apply_patch_call_output"),
        ]
    ),
    filler_size=st.integers(min_value=300_000, max_value=400_000),
)
@settings(max_examples=8, deadline=None)
def test_compact_trim_keeps_generated_tool_pairs(pair, filler_size):
    call_type, output_type = pair
    call = {
        "type": call_type,
        "name": "exec_command",
        "call_id": "call-generated",
        "arguments" if call_type == "function_call" else "input": "{}",
    }
    if call_type == "apply_patch_call":
        call = {
            "type": call_type,
            "call_id": "call-generated",
            "operation": {"patch": "noop"},
        }
    output = {"type": output_type, "call_id": "call-generated", "output": "result"}
    payload = cast(
        dict[str, JsonValue],
        {
            "input": [
                {"role": "assistant", "content": "x" * filler_size},
                call,
                output,
            ]
        },
    )

    _trim_compact_input_for_upstream(payload)
    trimmed_input = cast(list[JsonValue], payload["input"])

    assert call in trimmed_input
    assert output in trimmed_input
    assert _estimated_json_tokens(trimmed_input) <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS


@given(anchor=st.sampled_from(["goal", "plan"]), filler_size=st.integers(350_000, 450_000))
@settings(max_examples=8, deadline=None)
def test_compact_trim_keeps_generated_state_anchor(anchor, filler_size):
    anchor_text = (
        '<codex_internal_context source="goal">continue the goal</codex_internal_context>'
        if anchor == "goal"
        else "<collaboration_mode># Plan Mode"
    )
    anchor_item = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": anchor_text}],
    }
    payload = cast(
        dict[str, JsonValue],
        {
            "input": [
                {"role": "user", "content": "head"},
                {"role": "assistant", "content": "x" * filler_size},
                anchor_item,
                {"role": "user", "content": "latest"},
            ]
        },
    )

    _trim_compact_input_for_upstream(payload)
    trimmed_input = cast(list[JsonValue], payload["input"])

    assert anchor_item in trimmed_input
    assert _estimated_json_tokens(trimmed_input) <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS


@given(size=st.integers(min_value=400_000, max_value=500_000))
@settings(max_examples=8, deadline=None)
def test_compact_trim_rejects_generated_oversized_latest_item(size):
    payload = cast(
        dict[str, JsonValue],
        {
            "input": [
                {"role": "assistant", "content": "head"},
                {"role": "user", "content": "x" * size},
            ]
        },
    )

    with pytest.raises(ClientPayloadError) as raised:
        _trim_compact_input_for_upstream(payload)

    assert raised.value.param == "input"
    assert raised.value.code == "responses_compact_input_too_large"


def test_compact_trims_oversized_input_by_estimated_tokens_with_head_tail_and_marker():
    input_items = [
        {"role": "user", "content": "initial goal and instructions"},
        {"role": "assistant", "content": "x" * 500_000},
        {"role": "user", "content": "current plan"},
        {"role": "user", "content": "latest request"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert dumped_input[0] == input_items[0]
    assert dumped_input[-2:] == input_items[-2:]
    marker = cast(Mapping[str, object], dumped_input[1])
    assert marker["type"] == "message"
    assert marker["role"] == "user"
    content = cast(list[Mapping[str, str]], marker["content"])
    marker_text = content[0]["text"]
    assert marker_text.startswith("[compact trim] Omitted 1 input items")
    assert "estimated tokens" in marker_text
    assert "Required compact state anchors and retained input items remain in their original order" in marker_text
    assert "most recent context" not in marker_text
    assert "codex-lb" not in marker_text


def test_compact_trimming_preserves_oversized_responses_lite_prefix():
    additional_tools = {
        "type": "additional_tools",
        "role": "developer",
        "tools": [
            {
                "type": "custom",
                "name": "shell",
                "description": "x" * 60_000,
                "format": {"type": "grammar", "syntax": "lark"},
            }
        ],
    }
    developer_instructions = {
        "type": "message",
        "role": "developer",
        "content": "preserve these base instructions",
    }
    input_items = [
        additional_tools,
        developer_instructions,
        {"role": "assistant", "content": "middle context " + "y" * 500_000},
        {"role": "user", "content": "latest request"},
    ]

    request = ResponsesCompactRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": input_items,
        }
    )

    dumped_input = request.to_payload()["input"]
    assert isinstance(dumped_input, list)
    assert dumped_input[0:2] == [additional_tools, developer_instructions]
    assert input_items[2] not in dumped_input
    assert dumped_input[-1] == input_items[-1]


def test_compact_trimming_preserves_role_only_responses_lite_developer_message():
    additional_tools = {
        "type": "additional_tools",
        "role": "developer",
        "tools": [{"type": "custom", "name": "exec"}],
    }
    developer_message = {
        "role": "developer",
        "content": "developer instructions",
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            additional_tools,
            developer_message,
            {"role": "assistant", "content": "y" * 500_000},
            {"role": "user", "content": "latest request"},
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert additional_tools in dumped_input
    assert developer_message in dumped_input


def test_compact_rejects_responses_lite_prelude_that_exceeds_upstream_limit():
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [
                    {
                        "type": "custom",
                        "name": "exec",
                        "format": {
                            "type": "grammar",
                            "syntax": "lark",
                            "definition": "x" * 500_000,
                        },
                    }
                ],
            },
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "dev instructions"}],
            },
            {"type": "message", "role": "user", "content": "latest request"},
        ],
    }

    request = ResponsesCompactRequest.model_validate(payload)

    with pytest.raises(ClientPayloadError, match="cannot be trimmed without removing required state anchors") as raised:
        request.to_payload()

    assert raised.value.param == "input"
    assert raised.value.code == "responses_compact_input_too_large"


def test_compact_drops_optional_head_context_when_required_selection_fits():
    input_items = [
        {
            "type": "additional_tools",
            "role": "developer",
            "tools": [{"type": "custom", "name": "exec", "description": "a" * 4_000}],
        },
        {"type": "message", "role": "developer", "content": "prelude"},
        {"type": "message", "role": "user", "content": "h" * 32_000},
        {"type": "message", "role": "assistant", "content": "m" * 80_000},
        {"type": "message", "role": "developer", "content": "d" * 360_000},
        {"type": "message", "role": "user", "content": "z" * 4_000},
    ]
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped_input = request.to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert input_items[2] not in dumped_input
    for required_item in (input_items[0], input_items[1], input_items[4], input_items[5]):
        assert required_item in dumped_input
    wire_bytes = len(json.dumps(dumped_input, ensure_ascii=True, sort_keys=True).encode("utf-8"))
    assert wire_bytes <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS * _ESTIMATED_CHARS_PER_TOKEN


def test_compact_trimming_drops_oversized_leading_item():
    input_items = [
        {"role": "assistant", "content": "x" * 500_000},
        {"role": "user", "content": "latest request"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert dumped_input[-1] == input_items[-1]
    assert input_items[0] not in dumped_input
    marker = cast(Mapping[str, object], dumped_input[0])
    assert marker["type"] == "message"
    content = cast(list[Mapping[str, str]], marker["content"])
    assert content[0]["text"].startswith("[compact trim] Omitted 1 input items")


def test_compact_trimming_rejects_oversized_latest_item():
    input_items = [
        {"role": "user", "content": "initial instructions"},
        {"role": "assistant", "content": "middle context " + "y" * 500_000},
        {"role": "user", "content": "latest request " + "x" * 500_000},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)

    with pytest.raises(ClientPayloadError, match="exceeds the upstream size limit") as raised:
        request.to_payload()

    assert raised.value.param == "input"
    assert raised.value.code == "responses_compact_input_too_large"


def test_compact_trimming_elides_inline_image_from_required_latest_tool_output():
    latest_call = {
        "type": "custom_tool_call",
        "name": "view_image",
        "call_id": "call-latest-image",
        "input": "{}",
    }
    latest_output = {
        "type": "custom_tool_call_output",
        "call_id": "call-latest-image",
        "output": [
            {"type": "input_text", "text": "Image Size: 1512x982."},
            {
                "type": "input_image",
                "detail": "original",
                "image_url": "data:image/png;base64," + "A" * 500_000,
            },
        ],
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"role": "user", "content": "inspect the canvas"},
            latest_call,
            latest_output,
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert latest_call in dumped_input
    dumped_output = next(
        item for item in dumped_input if isinstance(item, dict) and item.get("type") == "custom_tool_call_output"
    )
    assert dumped_output["output"] == [
        {"type": "input_text", "text": "Image Size: 1512x982."},
        {
            "type": "input_text",
            "text": (
                "[compact trim] Omitted inline image bytes that were already observed before compaction "
                "(500022 encoded characters)."
            ),
        },
    ]
    assert "data:image/png;base64" not in json.dumps(dumped_input)
    wire_bytes = len(json.dumps(dumped_input, ensure_ascii=True, sort_keys=True).encode("utf-8"))
    assert wire_bytes <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS * _ESTIMATED_CHARS_PER_TOKEN


def test_compact_trimming_elides_mapping_shaped_required_tool_image_output():
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {
                "type": "custom_tool_call",
                "name": "view_image",
                "call_id": "call-mapping-image",
                "input": "{}",
            },
            {
                "type": "custom_tool_call_output",
                "call_id": "call-mapping-image",
                "output": {
                    "type": "input_image",
                    "image_url": "data:image/png;base64," + "A" * 500_000,
                },
            },
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    dumped_output = cast(Mapping[str, object], dumped_input[-1])
    assert dumped_output["output"] == {
        "type": "input_text",
        "text": (
            "[compact trim] Omitted inline image bytes that were already observed before compaction "
            "(500022 encoded characters)."
        ),
    }


def test_compact_trimming_elides_percent_encoded_image_url_in_string_output():
    image_url = "data:image/svg+xml,%3Csvg%3E" + "%20" * 170_000 + "%3C/svg%3E"
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"type": "function_call", "name": "render", "call_id": "call-svg", "arguments": "{}"},
            {
                "type": "function_call_output",
                "call_id": "call-svg",
                "output": f"rendered {image_url}",
            },
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert "data:image/svg+xml" not in json.dumps(dumped_input)
    assert "Omitted inline image bytes" in json.dumps(dumped_input)


def test_compact_trimming_prefers_lossless_context_trim_before_inline_image_elision():
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"role": "user", "content": "retain-middle-" + "x" * 250_000},
            {"type": "function_call", "name": "render", "call_id": "call-fit", "arguments": "{}"},
            {
                "type": "function_call_output",
                "call_id": "call-fit",
                "output": "data:image/png;base64," + "A" * 300_000,
            },
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert dumped_input[0] != payload["input"][0]
    assert "data:image/png;base64" in json.dumps(dumped_input)
    assert "Omitted inline image bytes" not in json.dumps(dumped_input)
    assert any(isinstance(item, dict) and item.get("type") == "message" for item in dumped_input)


def test_compact_trimming_elides_structured_chat_image_url_as_text_part():
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"type": "function_call", "name": "capture", "call_id": "call-chat-image", "arguments": "{}"},
            {
                "type": "function_call_output",
                "call_id": "call-chat-image",
                "output": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + "A" * 500_000, "detail": "high"},
                    }
                ],
            },
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    dumped_output = cast(Mapping[str, object], dumped_input[-1])
    assert dumped_output["output"] == [
        {
            "type": "text",
            "text": (
                "[compact trim] Omitted inline image bytes that were already observed before compaction "
                "(500022 encoded characters)."
            ),
        }
    ]


def test_compact_trimming_elides_bare_chat_image_url_as_text_part():
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"type": "function_call", "name": "capture", "call_id": "call-bare-chat-image", "arguments": "{}"},
            {
                "type": "function_call_output",
                "call_id": "call-bare-chat-image",
                "output": [
                    {
                        "type": "image_url",
                        "image_url": "data:image/png;base64," + "A" * 500_000,
                    }
                ],
            },
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    dumped_output = cast(Mapping[str, object], dumped_input[-1])
    assert dumped_output["output"] == [
        {
            "type": "text",
            "text": (
                "[compact trim] Omitted inline image bytes that were already observed before compaction "
                "(500022 encoded characters)."
            ),
        }
    ]


def test_compact_trimming_keeps_accepted_file_reference_while_eliding_inline_image():
    file_reference = {"type": "input_file", "file_id": "file-canvas"}
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"type": "custom_tool_call", "name": "view_image", "call_id": "call-file", "input": "{}"},
            {
                "type": "custom_tool_call_output",
                "call_id": "call-file",
                "output": [
                    file_reference,
                    {"type": "input_image", "image_url": "data:image/png;base64," + "A" * 500_000},
                ],
            },
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    latest_item = cast(Mapping[str, object], dumped_input[-1])
    assert file_reference in cast(list[object], latest_item["output"])
    assert "data:image/png;base64" not in json.dumps(dumped_input)


def test_compact_trimming_keeps_hosted_computer_screenshot_fail_closed():
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {
                "type": "computer_call",
                "call_id": "call-computer",
                "action": {"type": "screenshot"},
            },
            {
                "type": "computer_call_output",
                "call_id": "call-computer",
                "output": {
                    "type": "computer_screenshot",
                    "image_url": "data:image/png;base64," + "A" * 500_000,
                },
            },
        ],
    }

    with pytest.raises(ClientPayloadError) as raised:
        ResponsesCompactRequest.model_validate(payload).to_payload()

    assert raised.value.code == "responses_compact_input_too_large"
    assert raised.value.param == "input"
    # The error names the item compaction cannot slim, instead of only the generic size failure (#1950).
    message = str(raised.value)
    assert "cannot be trimmed without removing required state anchors" in message
    assert hosted_computer_screenshot_note(1, slimmer="compaction") in message


def test_compact_fail_closed_error_without_hosted_screenshot_keeps_generic_message():
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [
                    {
                        "type": "custom",
                        "name": "exec",
                        "format": {"type": "grammar", "syntax": "lark", "definition": "x" * 500_000},
                    }
                ],
            },
            {"type": "message", "role": "user", "content": "latest request"},
        ],
    }

    with pytest.raises(ClientPayloadError) as raised:
        ResponsesCompactRequest.model_validate(payload).to_payload()

    assert raised.value.code == "responses_compact_input_too_large"
    assert str(raised.value) == (
        "Compact input exceeds the upstream size limit and cannot be trimmed without removing required state anchors."
    )


def test_hosted_computer_screenshot_count_counts_only_inline_hosted_screenshots():
    inline = "data:image/png;base64,AAAA"
    items: list[JsonValue] = [
        {
            "type": "computer_call_output",
            "call_id": "a",
            "output": {"type": "computer_screenshot", "image_url": inline},
        },
        {
            "type": "computer_call_output",
            "call_id": "b",
            "output": {"type": "computer_screenshot", "image_url": inline},
        },
        {
            "type": "computer_call_output",
            "call_id": "c",
            "output": {"type": "computer_screenshot", "image_url": "https://example.com/shot.png"},
        },
        {
            "type": "computer_call_output",
            "call_id": "d",
            "output": {"type": "computer_screenshot", "file_id": "file-1"},
        },
        {"type": "function_call_output", "call_id": "e", "output": [{"type": "input_image", "image_url": inline}]},
        {"type": "computer_call", "call_id": "a", "action": {"type": "screenshot"}},
        "not an item",
    ]

    assert hosted_computer_screenshot_count(items) == 2
    assert hosted_computer_screenshot_count([]) == 0


def test_hosted_computer_screenshot_note_names_the_item_type_and_count():
    single = hosted_computer_screenshot_note(1, slimmer="compaction")
    plural = hosted_computer_screenshot_note(3, slimmer="codex-lb")

    assert "a hosted computer screenshot (computer_call_output with a computer_screenshot output)" in single
    assert "that compaction cannot slim; remove the screenshot or start a new thread." in single
    assert "3 hosted computer screenshots (computer_call_output with a computer_screenshot output)" in plural
    assert "that codex-lb cannot slim; remove the screenshots or start a new thread." in plural


def test_compact_trimming_elides_data_url_inside_string_tool_output():
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"type": "function_call", "name": "capture", "call_id": "call-string", "arguments": "{}"},
            {
                "type": "function_call_output",
                "call_id": "call-string",
                "output": "prefix data:image/png;base64," + "A" * 500_000 + " suffix",
            },
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    dumped_output = cast(Mapping[str, object], dumped_input[-1])
    output = cast(str, dumped_output["output"])
    assert output.startswith("prefix ")
    assert output.endswith(" suffix")
    assert "Omitted inline image bytes" in output
    assert "data:image/png;base64" not in output


def test_compact_trimming_keeps_latest_unobserved_user_inline_image():
    latest_image = {
        "type": "input_image",
        "image_url": "data:image/png;base64,AAAA",
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"role": "assistant", "content": "x" * 500_000},
            {"role": "user", "content": [latest_image]},
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    latest_item = cast(Mapping[str, object], dumped_input[-1])
    assert latest_image in cast(list[object], latest_item["content"])
    assert "Omitted inline image bytes" not in json.dumps(dumped_input)


def test_compact_trimming_preserves_latest_unmatched_tool_call():
    latest_call = {
        "type": "function_call",
        "name": "exec",
        "call_id": "call-latest",
        "arguments": "{}",
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"role": "assistant", "content": "x" * 500_000},
            latest_call,
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert latest_call in dumped_input


def test_compact_trimming_omits_latest_non_state_tool_pair_when_it_cannot_fit():
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {
                "type": "function_call",
                "name": "read_file",
                "call_id": "call-pair",
                "arguments": "x" * 450_000,
            },
            {"role": "assistant", "content": "middle"},
            {
                "type": "function_call_output",
                "call_id": "call-pair",
                "output": "latest result",
            },
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert payload["input"][0] not in dumped_input
    assert payload["input"][2] not in dumped_input
    assert any(
        isinstance(item, dict) and item.get("type") == "message" and "[compact trim]" in str(item.get("content"))
        for item in dumped_input
    )
    assert "most recent context" not in json.dumps(dumped_input)


def test_compact_trimming_omits_latest_non_state_tool_pair_when_marker_would_overflow_budget():
    call = {
        "type": "function_call",
        "name": "read_file",
        "call_id": "call-marker-budget",
        "arguments": "x" * 399_600,
    }
    output = {
        "type": "function_call_output",
        "call_id": "call-marker-budget",
        "output": "ok",
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"role": "assistant", "content": "old " + "y" * 500_000},
            call,
            output,
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert call not in dumped_input
    assert output not in dumped_input
    assert any("[compact trim]" in str(item) for item in dumped_input)


@pytest.mark.parametrize(
    ("anchor_field", "anchor_value"),
    [("previous_response_id", "resp_anchor"), ("conversation", "conv_anchor")],
)
def test_compact_trimming_preserves_latest_anchored_output_without_matching_call(
    anchor_field: str,
    anchor_value: str,
):
    output = {
        "type": "function_call_output",
        "call_id": "call-from-previous-response",
        "output": "latest tool result",
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        anchor_field: anchor_value,
        "input": [
            {"role": "assistant", "content": "old " + "y" * 500_000},
            output,
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert output in dumped_input


def _compact_call_item(item_type: str, call_id: str) -> dict[str, JsonValue]:
    item: dict[str, JsonValue] = {
        "type": item_type,
        "name": "read_file",
        "call_id": call_id,
    }
    if item_type == "function_call":
        item["arguments"] = "{}"
    elif item_type == "custom_tool_call":
        item["input"] = "{}"
    elif item_type == "apply_patch_call":
        item["operation"] = {"patch": "noop"}
    else:
        raise AssertionError(f"unexpected compact call type: {item_type}")
    return item


@pytest.mark.parametrize(
    ("supplied_call_type", "terminal_output_type"),
    [
        ("function_call", "custom_tool_call_output"),
        ("function_call", "apply_patch_call_output"),
        ("custom_tool_call", "function_call_output"),
        ("custom_tool_call", "apply_patch_call_output"),
        ("apply_patch_call", "function_call_output"),
        ("apply_patch_call", "custom_tool_call_output"),
    ],
)
def test_compact_anchored_output_ignores_reused_call_id_from_incompatible_tool_variant(
    supplied_call_type: str,
    terminal_output_type: str,
):
    supplied_call = _compact_call_item(supplied_call_type, "call-reused-across-variants")
    terminal_output = {
        "type": terminal_output_type,
        "call_id": "call-reused-across-variants",
        "output": "result from the call in the previous response",
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "previous_response_id": "resp_anchor",
        "input": [
            {"role": "assistant", "content": "old " + "x" * 500_000},
            supplied_call,
            {"role": "assistant", "content": "middle " + "y" * 500_000},
            terminal_output,
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert terminal_output in dumped_input
    assert supplied_call not in dumped_input


@pytest.mark.parametrize(
    ("matching_call_type", "intervening_call_type", "terminal_output_type"),
    [
        ("function_call", "custom_tool_call", "function_call_output"),
        ("custom_tool_call", "apply_patch_call", "custom_tool_call_output"),
        ("apply_patch_call", "function_call", "apply_patch_call_output"),
    ],
)
def test_compact_reused_call_id_selects_type_compatible_pair(
    matching_call_type: str,
    intervening_call_type: str,
    terminal_output_type: str,
):
    matching_call = _compact_call_item(matching_call_type, "call-reused-across-variants")
    intervening_call = _compact_call_item(intervening_call_type, "call-reused-across-variants")
    terminal_output = {
        "type": terminal_output_type,
        "call_id": "call-reused-across-variants",
        "output": "result from the matching supplied call",
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "previous_response_id": "resp_anchor",
        "input": [
            {"role": "assistant", "content": "old " + "x" * 500_000},
            matching_call,
            intervening_call,
            {"role": "assistant", "content": "middle " + "y" * 500_000},
            terminal_output,
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert matching_call in dumped_input
    assert terminal_output in dumped_input
    assert intervening_call not in dumped_input


@pytest.mark.parametrize(
    ("supplied_call_type", "terminal_output_type"),
    [
        ("custom_tool_call", "function_call_output"),
        ("function_call", "custom_tool_call_output"),
    ],
)
def test_compact_rejects_oversized_anchored_output_with_only_incompatible_supplied_call(
    supplied_call_type: str,
    terminal_output_type: str,
):
    supplied_call = _compact_call_item(supplied_call_type, "call-reused-across-variants")
    terminal_output = {
        "type": terminal_output_type,
        "call_id": "call-reused-across-variants",
        "output": "x" * 450_000,
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "previous_response_id": "resp_anchor",
        "input": [supplied_call, terminal_output],
    }

    with pytest.raises(ClientPayloadError, match="cannot be trimmed without removing required state anchors") as raised:
        ResponsesCompactRequest.model_validate(payload).to_payload()

    assert raised.value.param == "input"
    assert raised.value.code == "responses_compact_input_too_large"


def test_compact_rejects_oversized_anchored_output_when_reused_call_id_is_already_consumed():
    historical_call = _compact_call_item("function_call", "call-reused")
    historical_output = {
        "type": "function_call_output",
        "call_id": "call-reused",
        "output": "historical result",
    }
    terminal_output = {
        "type": "function_call_output",
        "call_id": "call-reused",
        "output": "x" * 450_000,
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "previous_response_id": "resp_anchor",
        "input": [historical_call, historical_output, {"role": "assistant", "content": "middle"}, terminal_output],
    }

    with pytest.raises(ClientPayloadError, match="cannot be trimmed without removing required state anchors") as raised:
        ResponsesCompactRequest.model_validate(payload).to_payload()

    assert raised.value.param == "input"
    assert raised.value.code == "responses_compact_input_too_large"


def test_compact_anchored_output_does_not_reattach_consumed_reused_call_pair():
    historical_call = _compact_call_item("function_call", "call-reused")
    historical_output = {
        "type": "function_call_output",
        "call_id": "call-reused",
        "output": "historical " + "x" * 450_000,
    }
    terminal_output = {
        "type": "function_call_output",
        "call_id": "call-reused",
        "output": "current result",
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "previous_response_id": "resp_anchor",
        "input": [historical_call, historical_output, {"role": "assistant", "content": "middle"}, terminal_output],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert terminal_output in dumped_input
    assert historical_call not in dumped_input
    assert historical_output not in dumped_input


def test_compact_anchored_output_does_not_reattach_small_consumed_pair():
    historical_call = _compact_call_item("function_call", "call-reused-small")
    historical_output = {
        "type": "function_call_output",
        "call_id": "call-reused-small",
        "output": "historical result",
    }
    terminal_output = {
        "type": "function_call_output",
        "call_id": "call-reused-small",
        "output": "current result",
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "previous_response_id": "resp_anchor",
        "input": [historical_call, historical_output, {"role": "assistant", "content": "x" * 500_000}, terminal_output],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert terminal_output in dumped_input
    assert historical_call not in dumped_input
    assert historical_output not in dumped_input


def test_compact_trimming_rejects_oversized_latest_apply_patch_pair():
    call = {
        "type": "apply_patch_call",
        "call_id": "call-side-effect",
        "operation": {"patch": "x" * 450_000},
    }
    output = {
        "type": "apply_patch_call_output",
        "call_id": "call-side-effect",
        "output": "applied",
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"role": "assistant", "content": "old " + "y" * 500_000},
            call,
            output,
        ],
    }

    with pytest.raises(ClientPayloadError, match="cannot be trimmed without removing required state anchors") as raised:
        ResponsesCompactRequest.model_validate(payload).to_payload()

    assert raised.value.param == "input"
    assert raised.value.code == "responses_compact_input_too_large"


def test_compact_trimming_keeps_latest_non_state_tool_pair_when_it_fits():
    call = {
        "type": "function_call",
        "name": "read_file",
        "call_id": "call-pair",
        "arguments": "{}",
    }
    output = {
        "type": "function_call_output",
        "call_id": "call-pair",
        "output": "latest result",
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"role": "assistant", "content": "x" * 500_000},
            call,
            output,
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert call in dumped_input
    assert output in dumped_input


def test_compact_trimming_omits_oversized_latest_custom_tool_output():
    call = {
        "type": "custom_tool_call",
        "name": "read_file",
        "call_id": "call-large-output",
        "input": "read a large generated file",
    }
    output = {
        "type": "custom_tool_call_output",
        "call_id": "call-large-output",
        "output": "x" * 492_000,
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"role": "user", "content": "continue the task"},
            call,
            output,
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert call not in dumped_input
    assert output not in dumped_input
    assert dumped_input[0] == payload["input"][0]
    assert any("[compact trim]" in str(item) for item in dumped_input)


def test_compact_rejects_unicode_item_that_expands_past_wire_budget():
    def request_with_content(content: str) -> ResponsesCompactRequest:
        return ResponsesCompactRequest.model_validate(
            {
                "model": "gpt-5.1",
                "instructions": "hi",
                "input": [{"role": "user", "content": content}],
            }
        )

    assert request_with_content("x" * 40_000).to_payload()["input"]

    with pytest.raises(ClientPayloadError, match="exceeds the upstream size limit") as raised:
        request_with_content("😀" * 40_000).to_payload()

    assert raised.value.param == "input"
    assert raised.value.code == "responses_compact_input_too_large"


def test_compact_trimming_preserves_codex_goal_context_anchor_from_middle():
    goal_context = {
        "type": "message",
        "role": "user",
        "content": [
            {
                "type": "input_text",
                "text": (
                    '<codex_internal_context source="goal">\n'
                    "Continue working toward the active thread goal.\n"
                    "<objective>fix the live incident</objective>\n"
                    "</codex_internal_context>"
                ),
            }
        ],
    }
    input_items = [
        {"role": "user", "content": "initial instructions"},
        {"role": "assistant", "content": "x" * 300_000},
        goal_context,
        {"role": "assistant", "content": "y" * 300_000},
        {"role": "user", "content": "latest request"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert dumped_input[0] == input_items[0]
    assert goal_context in dumped_input
    assert dumped_input[-1] == input_items[-1]


def test_compact_trimming_preserves_non_message_developer_directive_from_middle():
    developer_directive = {
        "type": "future_directive",
        "role": "developer",
        "directive": {"mode": "strict", "budget": 3},
    }
    input_items = [
        {"role": "user", "content": "initial instructions"},
        {"role": "assistant", "content": "x" * 300_000},
        developer_directive,
        # Large enough to exhaust the tail budget on its own, so the directive
        # in the middle survives only if it is treated as a trim anchor.
        {"role": "assistant", "content": "y" * 500_000},
        {"role": "user", "content": "latest request"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert dumped_input[0] == input_items[0]
    assert developer_directive in dumped_input
    assert dumped_input[-1] == input_items[-1]
    # Trimming actually occurred: the oversized filler items were dropped.
    assert input_items[1] not in dumped_input
    assert input_items[3] not in dumped_input


def test_compact_trimming_preserves_plan_and_goal_tool_call_outputs():
    update_plan_call = {
        "type": "function_call",
        "name": "update_plan",
        "call_id": "call_plan",
        "arguments": '{"plan":[{"step":"keep state","status":"in_progress"}]}',
    }
    update_plan_output = {
        "type": "function_call_output",
        "call_id": "call_plan",
        "output": "Plan updated",
    }
    unrelated_output = {
        "type": "function_call_output",
        "call_id": "call_other",
        "output": "large unrelated output " + "z" * 500_000,
    }
    input_items = [
        {"role": "user", "content": "initial instructions"},
        {"role": "assistant", "content": "x" * 300_000},
        update_plan_call,
        unrelated_output,
        update_plan_output,
        {"role": "user", "content": "latest request"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert update_plan_call in dumped_input
    assert update_plan_output in dumped_input
    assert unrelated_output not in dumped_input


def test_compact_trimming_preserves_historical_side_effect_tool_pair():
    pr_create_call = {
        "type": "function_call",
        "name": "exec_command",
        "call_id": "call-gitea-pr-create",
        "arguments": json.dumps(
            {
                "cmd": "tea-cli pulls create --repo postgis/postgis --head Komzpa:fix/docs-solid-renderer-6105",
                "workdir": "/home/kom/proj/ai_pr/postgis-docs-solid-renderer-6105",
            }
        ),
    }
    pr_create_output = {
        "type": "function_call_output",
        "call_id": "call-gitea-pr-create",
        "output": "Created pull request https://gitea.osgeo.org/postgis/postgis/pulls/478",
    }
    input_items = [
        {"role": "user", "content": "open a PostGIS Gitea PR"},
        {"role": "assistant", "content": "pre-side-effect filler " + "x" * 260_000},
        pr_create_call,
        pr_create_output,
        {"role": "assistant", "content": "post-side-effect filler " + "y" * 260_000},
        {"role": "user", "content": "continue after compaction"},
    ]
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": input_items,
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert pr_create_call in dumped_input
    assert pr_create_output in dumped_input
    assert input_items[1] not in dumped_input
    assert input_items[4] not in dumped_input


@pytest.mark.parametrize("tool_name", ["exec", "collaboration"])
def test_compact_trimming_preserves_historical_code_mode_side_effect_pair(tool_name: str):
    side_effect_call = {
        "type": "custom_tool_call",
        "name": tool_name,
        "call_id": f"call-{tool_name}",
        "input": json.dumps({"command": "git status --short"}),
    }
    side_effect_output = {
        "type": "custom_tool_call_output",
        "call_id": f"call-{tool_name}",
        "output": "clean",
    }
    ordinary_tail = {"role": "assistant", "content": "ordinary tail " + "x" * 300_000}
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"role": "user", "content": "perform a code-mode action"},
            {"role": "assistant", "content": "prefix " + "y" * 260_000},
            side_effect_call,
            side_effect_output,
            ordinary_tail,
            {"role": "user", "content": "continue after compaction"},
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert side_effect_call in dumped_input
    assert side_effect_output in dumped_input
    assert ordinary_tail not in dumped_input


def test_compact_trimming_drops_side_effect_call_without_a_usable_pair_key():
    orphaned_side_effect_call = {
        "type": "custom_tool_call",
        "name": "exec",
        "input": json.dumps({"command": "git status --short"}),
    }
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"role": "assistant", "content": "prefix " + "x" * 500_000},
            orphaned_side_effect_call,
            {"role": "assistant", "content": "ordinary tail " + "y" * 500_000},
            {"role": "user", "content": "continue after compaction"},
        ],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert orphaned_side_effect_call not in dumped_input


def test_compact_trimming_never_emits_unkeyed_side_effect_from_ordinary_head_retention():
    orphaned_side_effect_call = {
        "type": "custom_tool_call",
        "name": "exec",
        "input": json.dumps({"command": "git status --short"}),
    }
    filler = {"role": "assistant", "content": "oversized " + "x" * 500_000}
    latest = {"role": "user", "content": "continue after compaction"}
    input_items = [orphaned_side_effect_call, filler, latest]

    dumped_input = ResponsesCompactRequest.model_validate(
        {"model": "gpt-5.6-sol", "instructions": "", "input": input_items}
    ).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert orphaned_side_effect_call not in dumped_input


def test_compact_trimming_rejects_unkeyed_required_latest_side_effect():
    orphaned_side_effect_call = {
        "type": "custom_tool_call",
        "name": "exec",
        "input": json.dumps({"command": "git status --short"}),
    }
    request = ResponsesCompactRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [
                {"role": "assistant", "content": "oversized " + "x" * 500_000},
                {"role": "user", "content": "continue after compaction"},
                orphaned_side_effect_call,
            ],
        }
    )

    with pytest.raises(ClientPayloadError) as exc_info:
        request.to_payload()

    assert exc_info.value.code == "responses_compact_input_too_large"
    assert exc_info.value.param == "input"


def test_compact_final_wire_fit_drops_side_effect_pairs_atomically():
    pairs: list[tuple[JsonValue, JsonValue]] = []
    input_items: list[JsonValue] = []
    for index in range(3):
        input_items.append({"role": "assistant", "content": f"omit-{index} " + "z" * 500_000})
        call = {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": f"call-wire-fit-{index}",
            "input": "{}",
        }
        output = {
            "type": "custom_tool_call_output",
            "call_id": f"call-wire-fit-{index}",
            "output": "x" * 132_900,
        }
        pairs.append((call, output))
        input_items.extend([call, output])
    latest = {"role": "user", "content": "continue after compaction"}
    input_items.append(latest)

    dumped_input = ResponsesCompactRequest.model_validate(
        {"model": "gpt-5.6-sol", "instructions": "", "input": input_items}
    ).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert latest in dumped_input
    assert all((call in dumped_input) == (output in dumped_input) for call, output in pairs)
    assert _estimated_json_tokens(dumped_input) <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS


def test_compact_trimming_drops_optional_head_before_historical_side_effect_pair():
    side_effect_call = {
        "type": "custom_tool_call",
        "name": "exec",
        "call_id": "call-historical-exec",
        "input": json.dumps({"command": "git status --short"}),
    }
    side_effect_output = {
        "type": "custom_tool_call_output",
        "call_id": "call-historical-exec",
        "output": "historical output " + "x" * 350_000,
    }
    optional_head = {"role": "user", "content": "optional head " + "y" * 60_000}
    latest_request = {"role": "user", "content": "continue after compaction"}
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [optional_head, side_effect_call, side_effect_output, latest_request],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert side_effect_call in dumped_input
    assert side_effect_output in dumped_input
    assert optional_head not in dumped_input
    assert latest_request in dumped_input


def test_compact_trimming_drops_old_side_effect_pairs_when_anchor_set_exceeds_budget():
    input_items: list[JsonValue] = [{"role": "user", "content": "initial request"}]
    old_side_effect_pairs: list[tuple[JsonValue, JsonValue]] = []
    for index in range(14):
        call = {
            "type": "function_call",
            "name": "exec_command",
            "call_id": f"call-side-effect-{index}",
            "arguments": json.dumps({"cmd": f"long-running-command-{index}"}),
        }
        output = {
            "type": "function_call_output",
            "call_id": f"call-side-effect-{index}",
            "output": "historical side effect output " + str(index) + " " + "x" * 32_000,
        }
        old_side_effect_pairs.append((call, output))
        input_items.extend([call, output])
    latest_call = {
        "type": "function_call",
        "name": "exec_command",
        "call_id": "call-latest-side-effect",
        "arguments": json.dumps({"cmd": "git status --short"}),
    }
    latest_output = {
        "type": "function_call_output",
        "call_id": "call-latest-side-effect",
        "output": "clean",
    }
    latest_request = {"role": "user", "content": "continue after compaction"}
    input_items.extend([latest_call, latest_output, latest_request])
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": input_items,
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert latest_call in dumped_input
    assert latest_output in dumped_input
    assert latest_request in dumped_input
    assert any(call not in dumped_input and output not in dumped_input for call, output in old_side_effect_pairs)
    wire_bytes = len(json.dumps(dumped_input, ensure_ascii=True, sort_keys=True).encode("utf-8"))
    assert wire_bytes <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS * _ESTIMATED_CHARS_PER_TOKEN


def test_compact_state_anchor_matches_duplicate_call_id_by_occurrence():
    historical_call = {
        "type": "function_call",
        "name": "read_file",
        "call_id": "call-reused",
        "arguments": "{}",
    }
    historical_output = {
        "type": "function_call_output",
        "call_id": "call-reused",
        "output": "historical " + "z" * 500_000,
    }
    state_call = {
        "type": "function_call",
        "name": "update_plan",
        "call_id": "call-reused",
        "arguments": "{}",
    }
    state_output = {
        "type": "function_call_output",
        "call_id": "call-reused",
        "output": "Plan updated",
    }
    latest = {"role": "user", "content": "continue"}
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [historical_call, historical_output, state_call, state_output, latest],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert historical_output not in dumped_input
    assert state_call in dumped_input
    assert state_output in dumped_input
    assert latest in dumped_input


def test_compact_backtracking_drops_optional_tool_pair_when_markers_exceed_budget():
    optional_call = {
        "type": "function_call",
        "name": "exec",
        "call_id": "call-optional",
        "arguments": "{}",
    }
    optional_output = {
        "type": "function_call_output",
        "call_id": "call-optional",
        "output": "o" * 2_000,
    }
    omitted = {"role": "assistant", "content": "x" * 500_000}
    first_anchor = {
        "role": "user",
        "content": '<codex_internal_context source="goal">\n' + "a" * 198_535,
    }
    second_anchor = {
        "role": "user",
        "content": "<collaboration_mode># Plan Mode\n" + "b" * 198_535,
    }
    latest = {"role": "user", "content": "continue"}
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [optional_call, optional_output, omitted, first_anchor, omitted, second_anchor, latest],
    }

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert optional_call not in dumped_input
    assert optional_output not in dumped_input
    assert first_anchor in dumped_input
    assert second_anchor in dumped_input
    assert latest in dumped_input
    wire_bytes = len(json.dumps(dumped_input, ensure_ascii=True, sort_keys=True).encode("utf-8"))
    assert wire_bytes <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS * _ESTIMATED_CHARS_PER_TOKEN


def test_compact_backtracking_keeps_code_mode_pair_before_optional_head_context():
    optional_head = {"role": "user", "content": "h" * 2_300}
    optional_call = {
        "type": "function_call",
        "name": "exec",
        "call_id": "call-optional",
        "arguments": "{}",
    }
    optional_output = {
        "type": "function_call_output",
        "call_id": "call-optional",
        "output": "ok",
    }
    omitted = {"role": "assistant", "content": "x" * 500_000}
    anchors = [
        {
            "role": "user",
            "content": '<codex_internal_context source="goal">\n' + chr(ord("a") + index) * 39_375,
        }
        for index in range(10)
    ]
    latest = {"role": "user", "content": "continue"}
    input_items: list[JsonValue] = [optional_head, optional_call, optional_output, omitted]
    for anchor in anchors:
        input_items.extend([anchor, omitted])
    input_items.append(latest)
    payload = {"model": "gpt-5.6-sol", "instructions": "", "input": input_items}

    dumped_input = ResponsesCompactRequest.model_validate(payload).to_payload()["input"]

    assert isinstance(dumped_input, list)
    assert optional_head not in dumped_input
    assert optional_call in dumped_input
    assert optional_output in dumped_input
    assert all(anchor in dumped_input for anchor in anchors)
    assert latest in dumped_input


def test_compact_trimming_keeps_selected_tool_outputs_with_matching_calls():
    tool_call = {
        "type": "function_call",
        "name": "lookup",
        "call_id": "call_tail",
        "arguments": "{}",
    }
    tool_output = {
        "type": "function_call_output",
        "call_id": "call_tail",
        "output": "tail output",
    }
    input_items = [
        {"role": "user", "content": "initial instructions"},
        {"role": "assistant", "content": "x" * 500_000},
        tool_call,
        {"role": "assistant", "content": "y" * 500_000},
        tool_output,
        {"role": "user", "content": "latest request"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert tool_call in dumped_input
    assert tool_output in dumped_input


def test_compact_trimming_keeps_selected_tool_calls_with_matching_outputs():
    tool_call = {
        "type": "function_call",
        "name": "lookup",
        "call_id": "call_head",
        "arguments": "{}",
    }
    tool_output = {
        "type": "function_call_output",
        "call_id": "call_head",
        "output": "head output",
    }
    input_items = [
        tool_call,
        {"role": "assistant", "content": "x" * 500_000},
        tool_output,
        {"role": "assistant", "content": "y" * 500_000},
        {"role": "user", "content": "latest request"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert tool_call in dumped_input
    assert tool_output in dumped_input


def test_compact_trimming_reconciles_duplicate_tool_call_ids_by_occurrence():
    first_tool_call = {
        "type": "function_call",
        "name": "shell",
        "call_id": "call_reused",
        "arguments": '{"cmd":"long-running"}',
    }
    first_tool_output = {
        "type": "function_call_output",
        "call_id": "call_reused",
        "output": "huge historical output " + "z" * 500_000,
    }
    latest_tool_call = {
        "type": "function_call",
        "name": "shell",
        "call_id": "call_reused",
        "arguments": '{"cmd":"status"}',
    }
    latest_tool_output = {
        "type": "function_call_output",
        "call_id": "call_reused",
        "output": "Process exited",
    }
    input_items = [
        first_tool_call,
        first_tool_output,
        {"role": "assistant", "content": "x" * 500_000},
        latest_tool_call,
        latest_tool_output,
        {"role": "user", "content": "latest request"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert first_tool_call not in dumped_input
    assert first_tool_output not in dumped_input
    assert latest_tool_call in dumped_input
    assert latest_tool_output in dumped_input


def test_compact_trimming_drops_head_tool_call_when_output_exceeds_budget():
    tool_call = {
        "type": "function_call",
        "name": "lookup",
        "call_id": "call_head_large_output",
        "arguments": "{}",
    }
    tool_output = {
        "type": "function_call_output",
        "call_id": "call_head_large_output",
        "output": "huge historical tool output " + "z" * 500_000,
    }
    input_items = [
        tool_call,
        {"role": "assistant", "content": "x" * 500_000},
        tool_output,
        {"role": "user", "content": "latest request"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert tool_call not in dumped_input
    assert tool_output not in dumped_input
    assert dumped_input[-1] == input_items[-1]


def test_compact_trimming_drops_selected_tool_outputs_without_matching_calls():
    orphan_output = {
        "type": "function_call_output",
        "call_id": "call_missing",
        "output": "tail output",
    }
    input_items = [
        {"role": "user", "content": "initial instructions"},
        {"role": "assistant", "content": "x" * 500_000},
        {"role": "assistant", "content": "y" * 500_000},
        orphan_output,
        {"role": "user", "content": "latest request"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert orphan_output not in dumped_input


def test_compact_trimming_drops_selected_tool_calls_without_matching_outputs():
    orphan_call = {
        "type": "function_call",
        "name": "lookup",
        "call_id": "call_missing_output",
        "arguments": "{}",
    }
    input_items = [
        orphan_call,
        {"role": "assistant", "content": "x" * 500_000},
        {"role": "assistant", "content": "y" * 500_000},
        {"role": "user", "content": "latest request"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": input_items,
    }

    request = ResponsesCompactRequest.model_validate(payload)
    dumped = request.to_payload()
    dumped_input = dumped["input"]

    assert isinstance(dumped_input, list)
    assert orphan_call not in dumped_input


def test_v1_compact_strips_tool_fields():
    payload = {
        "model": "gpt-5.1",
        "input": "hello",
        "tools": [{"type": "image_generation"}],
        "tool_choice": {"type": "image_generation"},
        "parallel_tool_calls": True,
    }
    request = V1ResponsesCompactRequest.model_validate(payload).to_compact_request()

    dumped = request.to_payload()
    assert "tools" not in dumped
    assert "tool_choice" not in dumped
    assert dumped["parallel_tool_calls"] is False


def test_v1_compact_messages_convert():
    payload = {
        "model": "gpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
    }
    request = V1ResponsesCompactRequest.model_validate(payload).to_compact_request()

    assert isinstance(request, ResponsesCompactRequest)
    assert request.instructions == ""
    assert request.input == [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}]


def test_v1_compact_input_string_passthrough():
    payload = {"model": "gpt-5.1", "input": "hello"}
    request = V1ResponsesCompactRequest.model_validate(payload).to_compact_request()

    assert request.input == [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}]


def test_v1_compact_reasoning_passthrough():
    payload = {
        "model": "gpt-5.1",
        "input": "hello",
        "reasoning": {"effort": "high"},
    }
    request = V1ResponsesCompactRequest.model_validate(payload).to_compact_request()

    assert request.reasoning is not None
    assert request.reasoning.effort == "high"


def test_v1_compact_store_omitted_defaults_to_false():
    payload = {"model": "gpt-5.1", "input": "hello"}
    request = V1ResponsesCompactRequest.model_validate(payload).to_compact_request()

    assert request.store is False
    assert "store" not in request.to_payload()


def test_v1_compact_store_true_is_coerced_to_false():
    payload = {"model": "gpt-5.1", "input": "hello", "store": True}
    request = V1ResponsesCompactRequest.model_validate(payload)
    compact = request.to_compact_request()
    assert compact.store is False


def test_responses_normalizes_assistant_input_text_to_output_text():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [
            {"role": "assistant", "content": [{"type": "input_text", "text": "Prior answer"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "Continue"}]},
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.input == [
        {"role": "assistant", "content": [{"type": "output_text", "text": "Prior answer"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "Continue"}]},
    ]


def test_v1_assistant_messages_normalize_to_output_text():
    payload = {
        "model": "gpt-5.1",
        "messages": [
            {"role": "assistant", "content": "Prior answer"},
            {"role": "user", "content": "Continue"},
        ],
    }
    request = V1ResponsesRequest.model_validate(payload).to_responses_request()

    assert request.input == [
        {"role": "assistant", "content": [{"type": "output_text", "text": "Prior answer"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "Continue"}]},
    ]


def test_responses_normalizes_assistant_object_content_to_array():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [{"role": "assistant", "content": {"type": "input_text", "text": "Prior answer"}}],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.input == [{"role": "assistant", "content": [{"type": "output_text", "text": "Prior answer"}]}]


def test_responses_normalizes_tool_role_input_item_to_function_call_output():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": [{"type": "input_text", "text": '{"ok":true}'}],
            }
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.input == [{"type": "function_call_output", "call_id": "call_1", "output": '{"ok":true}'}]


def test_responses_normalizes_tool_role_input_item_with_camel_call_id():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [
            {
                "role": "tool",
                "toolCallId": "call_1",
                "content": [{"type": "input_text", "text": '{"ok":true}'}],
            }
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.input == [{"type": "function_call_output", "call_id": "call_1", "output": '{"ok":true}'}]


def test_responses_normalizes_tool_role_input_item_preserves_part_order_without_delimiters():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": [
                    {"type": "input_text", "text": '{"a":'},
                    {"type": "input_text", "text": ""},
                    {"type": "input_text", "text": "1}"},
                ],
            }
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.input == [{"type": "function_call_output", "call_id": "call_1", "output": '{"a":1}'}]


def test_responses_normalizes_tool_role_input_item_preserves_output_field():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [
            {
                "role": "tool",
                "call_id": "call_1",
                "output": '{"ok":true}',
            }
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.input == [{"type": "function_call_output", "call_id": "call_1", "output": '{"ok":true}'}]


def test_responses_normalizes_tool_role_input_item_uses_content_when_output_is_null():
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [
            {
                "role": "tool",
                "call_id": "call_1",
                "output": None,
                "content": '{"ok":true}',
            }
        ],
    }
    request = ResponsesRequest.model_validate(payload)

    assert request.input == [{"type": "function_call_output", "call_id": "call_1", "output": '{"ok":true}'}]


def test_v1_tool_messages_normalize_to_function_call_output():
    payload = {
        "model": "gpt-5.1",
        "messages": [
            {"role": "assistant", "content": "Running tool."},
            {"role": "tool", "tool_call_id": "call_1", "content": '{"ok":true}'},
            {"role": "user", "content": "Continue"},
        ],
    }
    request = V1ResponsesRequest.model_validate(payload).to_responses_request()

    assert request.input == [
        {"role": "assistant", "content": [{"type": "output_text", "text": "Running tool."}]},
        {"type": "function_call_output", "call_id": "call_1", "output": '{"ok":true}'},
        {"role": "user", "content": [{"type": "input_text", "text": "Continue"}]},
    ]


def test_v1_assistant_tool_calls_normalize_to_function_call():
    payload = {
        "model": "gpt-5.1",
        "messages": [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": '{"q":"abc"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": '{"ok":true}'},
            {"role": "user", "content": "Continue"},
        ],
    }
    request = V1ResponsesRequest.model_validate(payload).to_responses_request()

    assert request.input == [
        {"role": "assistant", "content": [{"type": "output_text", "text": ""}]},
        {"type": "function_call", "call_id": "call_1", "name": "lookup", "arguments": '{"q":"abc"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": '{"ok":true}'},
        {"role": "user", "content": [{"type": "input_text", "text": "Continue"}]},
    ]


def test_v1_tool_message_accepts_tool_call_id_camel_case():
    payload = {
        "model": "gpt-5.1",
        "messages": [
            {"role": "tool", "toolCallId": "call_1", "content": '{"ok":true}'},
            {"role": "user", "content": "Continue"},
        ],
    }
    request = V1ResponsesRequest.model_validate(payload).to_responses_request()

    assert request.input == [
        {"type": "function_call_output", "call_id": "call_1", "output": '{"ok":true}'},
        {"role": "user", "content": [{"type": "input_text", "text": "Continue"}]},
    ]


def test_v1_tool_message_requires_tool_call_id():
    payload = {
        "model": "gpt-5.1",
        "messages": [
            {"role": "tool", "content": '{"ok":true}'},
            {"role": "user", "content": "Continue"},
        ],
    }
    with pytest.raises(ClientPayloadError, match="tool messages must include 'tool_call_id'"):
        V1ResponsesRequest.model_validate(payload).to_responses_request()


def test_v1_rejects_unknown_message_role():
    payload = {
        "model": "gpt-5.1",
        "messages": [
            {"role": "moderator", "content": "Nope"},
            {"role": "user", "content": "Continue"},
        ],
    }
    with pytest.raises(ClientPayloadError, match="Unsupported message role"):
        V1ResponsesRequest.model_validate(payload).to_responses_request()


def test_responses_accepts_input_file_with_file_id_content_item():
    """Regression: ``input_file`` content items with a ``file_id`` were
    previously rejected. They are now allowed and forwarded verbatim so
    callers can reference uploads registered through the
    ``POST /backend-api/files`` upload protocol."""
    content = [
        {"type": "input_text", "text": "Summarize this file."},
        {"type": "input_file", "file_id": "file_abc"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [{"role": "user", "content": content}],
    }
    request = ResponsesRequest.model_validate(payload)
    assert request.input == [{"role": "user", "content": content}]


def test_responses_compact_accepts_input_file_with_file_id_content_item():
    content = [
        {"type": "input_text", "text": "Summarize this file."},
        {"type": "input_file", "file_id": "file_abc"},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [{"role": "user", "content": content}],
    }
    request = ResponsesCompactRequest.model_validate(payload)
    assert request.input == [{"role": "user", "content": content}]


def test_responses_accepts_top_level_input_file_with_file_id():
    """Top-level ``input_file`` items (sibling of role messages) were
    also rejected; they should now be forwarded as-is."""
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            {"type": "input_file", "file_id": "file_root"},
        ],
    }
    request = ResponsesRequest.model_validate(payload)
    forwarded = request.input
    assert isinstance(forwarded, list)
    assert {"type": "input_file", "file_id": "file_root"} in forwarded


def test_extract_input_file_ids_string_input_returns_empty_set():
    assert extract_input_file_ids("Hello world") == set()


@pytest.mark.parametrize("item_type", [[], {}])
def test_extract_input_file_ids_preserves_content_references_with_non_string_item_type(item_type):
    assert extract_input_file_ids(
        [{"type": item_type, "content": [{"type": "input_file", "file_id": "file_123"}]}]
    ) == {"file_123"}


def test_extract_input_file_ids_finds_actual_input_references_but_not_tool_metadata():
    input_value: list[JsonValue] = [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Summarize."},
                {"type": "input_file", "file_id": "file_a"},
            ],
        },
        {"type": "input_file", "file_id": "file_b"},
        {"type": "input_image", "file_id": "file_c"},
        # Duplicates and missing/blank ids are filtered out.
        {"type": "input_file", "file_id": "file_a"},
        {"type": "input_file", "file_id": ""},
        {"type": "input_file"},
        {
            "type": "custom_tool_call_output",
            "call_id": "call-file",
            "output": [{"type": "input_file", "file_id": "file_tool_output"}],
        },
        {
            "type": "custom_tool_call",
            "call_id": "call-metadata",
            "input": {"type": "input_file", "file_id": "file_call_metadata"},
        },
        {
            "type": "additional_tools",
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "parameters": {
                            "properties": {"fake_file": {"type": "input_file", "file_id": "file_tool_schema"}}
                        }
                    },
                }
            ],
        },
    ]
    assert extract_input_file_ids(input_value) == {"file_a", "file_b", "file_c", "file_tool_output"}


def test_input_image_file_reference_returns_file_id_from_input_image_file_id():
    assert _input_image_file_reference({"type": "input_image", "file_id": "file_img"}) == "file_img"


def test_input_image_file_reference_returns_file_id_from_sediment_url():
    assert _input_image_file_reference({"type": "input_image", "image_url": "sediment://file_img"}) == "file_img"


def test_input_image_file_reference_ignores_data_url():
    assert _input_image_file_reference({"type": "input_image", "image_url": "data:image/png;base64,AAAA"}) is None


def test_input_image_file_reference_ignores_https_url():
    assert _input_image_file_reference({"type": "input_image", "image_url": "https://example.com/a.png"}) is None


def test_extract_input_image_file_references_collects_multi_message_paths():
    input_value: list[JsonValue] = [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "ignore"},
                {"type": "input_image", "file_id": "file_a"},
            ],
        },
        {"type": "input_image", "image_url": "sediment://file_b"},
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": [
                {"type": "input_text", "text": "tool image"},
                {"type": "input_image", "file_id": "file_tool"},
            ],
        },
    ]

    references = extract_input_image_file_references(input_value)

    assert [(reference.item_index, reference.content_index, reference.file_id) for reference in references] == [
        (0, 1, "file_a"),
        (1, None, "file_b"),
        (2, None, "file_tool"),
    ]


def test_extract_input_image_file_references_collects_tool_output_paths():
    input_value: list[JsonValue] = [
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": [
                {"type": "input_text", "text": "ignore"},
                {"type": "input_image", "file_id": "file_tool"},
                {"type": "input_image", "image_url": "sediment://file_nested"},
            ],
        }
    ]

    references = extract_input_image_file_references(input_value)

    assert [(reference.item_index, reference.content_index, reference.file_id) for reference in references] == [
        (0, None, "file_tool"),
        (0, None, "file_nested"),
    ]


def test_to_payload_normalizes_persistent_configuration_update_on_outbound_copy():
    persistent_update = {"type": "configuration_update", "reasoning": {"effort": " PERSISTENT ", "summary": "auto"}}
    disabled_update = {"type": "configuration_update", "reasoning": {"effort": "disabled"}}
    high_update = {"type": "configuration_update", "reasoning": {"effort": "high"}}
    raw_input: list[JsonValue] = [
        {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        persistent_update,
        disabled_update,
        high_update,
    ]
    request = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "hi",
            "input": raw_input,
        }
    )

    outbound = request.to_payload()
    outbound_input = cast(list[dict[str, object]], outbound["input"])

    assert outbound_input[1] == {
        "type": "configuration_update",
        "reasoning": {"effort": "disabled", "summary": "auto"},
    }
    assert outbound_input[2] == {"type": "configuration_update", "reasoning": {"effort": "disabled"}}
    assert outbound_input[3] == {"type": "configuration_update", "reasoning": {"effort": "high"}}
    # Caller objects and parsed model input stay untouched.
    assert cast(dict[str, object], persistent_update["reasoning"])["effort"] == " PERSISTENT "
    assert cast(dict[str, object], cast(list[object], request.input)[1])["reasoning"] == {
        "effort": " PERSISTENT ",
        "summary": "auto",
    }

    compact = ResponsesCompactRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "hi",
            "input": [persistent_update, disabled_update],
        }
    )
    compact_outbound = compact.to_payload()
    compact_input = cast(list[dict[str, object]], compact_outbound["input"])
    assert compact_input[0] == {
        "type": "configuration_update",
        "reasoning": {"effort": "disabled", "summary": "auto"},
    }
    assert compact_input[1] == {"type": "configuration_update", "reasoning": {"effort": "disabled"}}
    assert cast(dict[str, object], persistent_update["reasoning"])["effort"] == " PERSISTENT "
