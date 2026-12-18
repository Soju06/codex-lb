from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    SerializeAsAny,
    SkipValidation,
    field_validator,
    model_validator,
)

from app.core.openai.exceptions import ClientPayloadError
from app.core.openai.tool_call_safety import is_downstream_side_effect_tool_call_item
from app.core.types import JsonObject, JsonValue
from app.core.utils.json_guards import is_json_list, is_json_mapping

type MutableJsonObject = dict[str, JsonValue]

# Passthrough request fields (``input``, ``tools``, ``messages``, ``schema``)
# arrive from ``json.loads`` and are forwarded upstream as-is, so validating
# every node against the recursive ``JsonValue`` union only burns CPU (a
# Python-level ``Mapping`` ABC ``isinstance`` per dict node) and copies the
# tree. ``SkipValidation`` keeps the client's objects; ``SerializeAsAny``
# (inner) serializes them by runtime type instead of through a wrap
# serializer, which keeps ``model_dump(mode="json")`` byte-identical and
# faster. Field validators still run, so shape checks live there. The
# subscript form expands to ``Annotated[T, SerializeAsAny(), SkipValidation()]``
# (``SerializeAsAny`` inner, ``SkipValidation`` outermost) and type-checks as ``T``.
type PassthroughJsonValue = SkipValidation[SerializeAsAny[JsonValue]]
type PassthroughJsonList = SkipValidation[SerializeAsAny[list[JsonValue]]]

# pydantic-core's serializer refuses container nesting deeper than ~250 levels
# (a 500 from ``model_dump`` long after validation); deep validation used to
# reject such bodies first (``recursion_loop`` -> 400), so the passthrough
# validators keep that contract with an explicit, cheaper depth check.
PASSTHROUGH_MAX_DEPTH = 200
_JSON_CONTAINER_TYPES = (dict, list)

_RESPONSES_INCLUDE_ALLOWLIST = {
    "code_interpreter_call.outputs",
    "computer_call_output.output.image_url",
    "file_search_call.results",
    "message.input_image.image_url",
    "message.output_text.logprobs",
    "output.encrypted_content",
    "reasoning.encrypted_content",
    "web_search_call.action.sources",
}

UNSUPPORTED_TOOL_TYPES = {
    "file_search",
    "code_interpreter",
    "computer_use",
    "computer_use_preview",
    "image_generation",
}

_TOOL_TYPE_ALIASES = {
    "web_search_preview": "web_search",
}

_INTERLEAVED_REASONING_KEYS = frozenset({"reasoning_content", "reasoning_details", "tool_calls", "function_call"})
_INTERLEAVED_REASONING_PART_TYPES = frozenset({"reasoning", "reasoning_content", "reasoning_details"})
_ASSISTANT_TEXT_PART_TYPES = frozenset({"text", "input_text", "output_text"})
_TOOL_TEXT_PART_TYPES = frozenset({"text", "input_text", "output_text", "refusal"})
_COMPACT_STATE_TOOL_NAMES = frozenset({"create_goal", "get_goal", "update_goal", "update_plan"})
# A call_id can be reused by different item protocols. Compact pairing must
# therefore keep each protocol's occurrence stream separate.
_COMPACT_TOOL_CALL_TYPE_BY_OUTPUT_TYPE: dict[str, str] = {
    "function_call_output": "function_call",
    "custom_tool_call_output": "custom_tool_call",
    "apply_patch_call_output": "apply_patch_call",
}
_COMPACT_TOOL_CALL_ITEM_TYPES = frozenset(_COMPACT_TOOL_CALL_TYPE_BY_OUTPUT_TYPE.values())
_COMPACT_TOOL_CALL_OUTPUT_ITEM_TYPES = frozenset(_COMPACT_TOOL_CALL_TYPE_BY_OUTPUT_TYPE)
_COMPACT_SIDE_EFFECT_TOOL_ITEM_TYPES = frozenset({"apply_patch_call", "apply_patch_call_output"})
_TOOL_CALL_ITEM_TYPES = frozenset(_COMPACT_TOOL_CALL_TYPE_BY_OUTPUT_TYPE.values())
_COMPACT_INLINE_IMAGE_DATA_URL_RE = re.compile(r"""data:image/[^,\s]+,[^\s"'<>]+""")
_GOAL_CONTINUATION_CONTEXT_PREFIX = '<codex_internal_context source="goal">'
_PLAN_MODE_CONTEXT_PREFIX = "<collaboration_mode># Plan Mode"
_EXPLICIT_PROMPT_CACHE_CONTENT_TYPES = frozenset({"input_text", "input_image", "input_file"})


def _json_mapping_or_none(value: JsonValue) -> Mapping[str, JsonValue] | None:
    if not is_json_mapping(value):
        return None
    return value


def _json_parts(value: JsonValue) -> list[JsonValue]:
    if is_json_list(value):
        return value
    return [value]


def normalize_tool_type(tool_type: str) -> str:
    return _TOOL_TYPE_ALIASES.get(tool_type, tool_type)


def normalize_tool_choice(choice: JsonValue | None) -> JsonValue | None:
    if not is_json_mapping(choice):
        return choice
    choice_mapping = choice
    tool_type = choice_mapping.get("type")
    if isinstance(tool_type, str):
        normalized_type = normalize_tool_type(tool_type)
        if normalized_type != tool_type:
            updated = dict(choice_mapping)
            updated["type"] = normalized_type
            return updated
    return choice


def validate_passthrough_depth(value: object, *, limit: int = PASSTHROUGH_MAX_DEPTH) -> None:
    """Reject JSON nested deeper than ``limit`` container levels (iterative walk over
    ``dict``/``list`` nodes; ``isinstance`` because the WebSocket parser yields ``dict`` subclasses)."""
    if not isinstance(value, _JSON_CONTAINER_TYPES):
        return
    frontier: list[object] = [value]
    depth = 0
    while frontier:
        depth += 1
        if depth > limit:
            raise ValueError(f"nesting exceeds {limit} levels")
        next_frontier: list[object] = []
        for node in frontier:
            children: Iterable[object] = node.values() if isinstance(node, dict) else cast(list[object], node)
            next_frontier.extend([child for child in children if isinstance(child, _JSON_CONTAINER_TYPES)])
        frontier = next_frontier


def validate_tool_types(tools: list[JsonValue], *, allow_builtin_tools: bool = False) -> list[JsonValue]:
    # ``tools`` skips pydantic's ``list`` validation, so the array check that
    # used to yield ``list_type`` lives here (same ``param``: ``tools``).
    if not isinstance(tools, list):
        raise ValueError("tools must be an array")
    normalized_tools: list[JsonValue] = []
    for tool in tools:
        if not is_json_mapping(tool):
            normalized_tools.append(tool)
            continue
        tool_mapping = tool
        tool_type = tool_mapping.get("type")
        if isinstance(tool_type, str):
            normalized_type = normalize_tool_type(tool_type)
            if normalized_type != tool_type:
                tool = dict(tool_mapping)
                tool["type"] = normalized_type
                tool_type = normalized_type
            if not allow_builtin_tools and tool_type in UNSUPPORTED_TOOL_TYPES:
                raise ValueError(f"Unsupported tool type: {tool_type}")
        normalized_tools.append(tool)
    return normalized_tools


def _is_input_file_with_id(item: Mapping[str, JsonValue]) -> bool:
    if item.get("type") != "input_file":
        return False
    file_id = item.get("file_id")
    return isinstance(file_id, str) and bool(file_id)


@dataclass(frozen=True, slots=True)
class InputImageFileReference:
    item_index: int
    content_index: int | None
    file_id: str


def _input_image_file_reference(item: Mapping[str, JsonValue]) -> str | None:
    if item.get("type") != "input_image":
        return None
    file_id = item.get("file_id")
    if isinstance(file_id, str) and file_id:
        return file_id
    image_url = item.get("image_url")
    if not isinstance(image_url, str) or not image_url.startswith("sediment://"):
        return None
    resolved = image_url.removeprefix("sediment://").strip()
    return resolved or None


def extract_input_file_ids(input_value: JsonValue) -> set[str]:
    """Return all ``file_id`` strings referenced by ``input_file`` / ``input_image`` items.

    Walks top-level input items, role-message ``content`` parts, and retained
    tool-output content, matching the actual reference shapes accepted by
    ``ResponsesRequest.input`` / ``ResponsesCompactRequest.input``. Tool
    metadata and arbitrary nested objects are deliberately not references.
    Returns an empty set when the input is a plain string or has no
    ``input_file`` parts. Used by the
    ``/responses`` flow to look up account pins recorded by
    ``POST /backend-api/files`` so the response request lands on the
    upstream account that registered the file (the upstream contract is
    account-scoped via ``chatgpt-account-id``).
    """
    if not is_json_list(input_value):
        return set()
    file_ids: set[str] = set()

    def collect_part(part: JsonValue) -> None:
        if not is_json_mapping(part):
            return
        if _is_input_file_with_id(part):
            file_id = part.get("file_id")
            if isinstance(file_id, str) and file_id:
                file_ids.add(file_id)
        image_file_id = _input_image_file_reference(part)
        if image_file_id is not None:
            file_ids.add(image_file_id)

    for item in input_value:
        if not is_json_mapping(item):
            continue
        collect_part(item)
        for part in _json_parts(item.get("content")):
            collect_part(part)
        item_type = item.get("type")
        if isinstance(item_type, str) and item_type in _COMPACT_TOOL_CALL_OUTPUT_ITEM_TYPES:
            for part in _json_parts(item.get("output")):
                collect_part(part)
    return file_ids


def _append_input_image_file_references(
    references: list[InputImageFileReference],
    value: JsonValue,
    *,
    item_index: int,
    content_index: int | None,
) -> None:
    if is_json_mapping(value):
        file_id = _input_image_file_reference(value)
        if file_id is not None:
            references.append(
                InputImageFileReference(
                    item_index=item_index,
                    content_index=content_index,
                    file_id=file_id,
                )
            )
        for child in value.values():
            _append_input_image_file_references(
                references,
                child,
                item_index=item_index,
                content_index=content_index,
            )
        return
    if is_json_list(value):
        for child in value:
            _append_input_image_file_references(
                references,
                child,
                item_index=item_index,
                content_index=content_index,
            )


def extract_input_image_file_references(input_value: JsonValue) -> list[InputImageFileReference]:
    if not is_json_list(input_value):
        return []
    references: list[InputImageFileReference] = []
    for item_index, item in enumerate(input_value):
        if not is_json_mapping(item):
            continue
        item_mapping = item
        top_level_file_id = _input_image_file_reference(item_mapping)
        if top_level_file_id is not None:
            references.append(
                InputImageFileReference(
                    item_index=item_index,
                    content_index=None,
                    file_id=top_level_file_id,
                )
            )
        content = item_mapping.get("content")
        if is_json_list(content):
            parts: list[JsonValue] = content
        elif is_json_mapping(content):
            parts = [content]
        else:
            parts = []
        for content_index, part in enumerate(parts):
            _append_input_image_file_references(
                references,
                part,
                item_index=item_index,
                content_index=content_index,
            )
        output = item_mapping.get("output")
        _append_input_image_file_references(
            references,
            output,
            item_index=item_index,
            content_index=None,
        )
    return references


def _is_preserved_non_message_directive(item: Mapping[str, JsonValue]) -> bool:
    # Shared preservation rule: any system/developer-role input item whose type
    # is present and not "message" must reach upstream byte-identical. It gates
    # instruction hoisting, input sanitization, and compact trim anchoring.
    if item.get("role") not in ("system", "developer"):
        return False
    item_type = item.get("type")
    return item_type is not None and item_type != "message"


def _extract_non_string_tool_output_ids(input_items: list[JsonValue]) -> dict[int, JsonValue]:
    raw_ids: dict[int, JsonValue] = {}
    sanitized_index = 0
    for item in input_items:
        item_mapping = _json_mapping_or_none(item)
        if item_mapping is not None and _is_preserved_non_message_directive(item_mapping):
            sanitized_index += 1
            continue
        sanitized_item = _sanitize_interleaved_reasoning_input_item(item)
        if sanitized_item is None:
            continue
        sanitized_mapping = _json_mapping_or_none(sanitized_item)
        if sanitized_mapping is not None and sanitized_mapping.get("role") == "tool" and "id" in sanitized_mapping:
            item_id = sanitized_mapping["id"]
            if not isinstance(item_id, str):
                raw_ids[sanitized_index] = item_id
        sanitized_index += 1
    return raw_ids


def _sanitize_input_items(input_items: list[JsonValue]) -> list[JsonValue]:
    sanitized_input: list[JsonValue] = []
    for item in input_items:
        item_mapping = _json_mapping_or_none(item)
        if item_mapping is not None and _is_preserved_non_message_directive(item_mapping):
            # Preserved directives are forwarded unchanged; the interleaved
            # reasoning sanitizer targets assistant-message echo fields and
            # must not strip keys such as tool_calls or reasoning_content
            # from a typed directive.
            sanitized_input.append(item)
            continue
        sanitized_item = _sanitize_interleaved_reasoning_input_item(item)
        if sanitized_item is None:
            continue
        sanitized_input.append(_normalize_role_input_item(sanitized_item))
    return sanitized_input


def _normalize_responses_input_instructions_with_positions(
    data: JsonValue, *, keep_json_mode_instructions: bool = False
) -> tuple[JsonValue, tuple[int, ...]]:
    if not is_json_mapping(data):
        return data, ()
    input_value = data.get("input")
    if not is_json_list(input_value):
        return data, ()
    # Codex deliberately places the Lite tool bundle and base instructions in
    # the input prefix. Keep that wire shape intact instead of lifting its
    # developer message into the top-level ``instructions`` field.
    if responses_input_uses_lite_tools(input_value):
        return data, ()
    keep_json_mentions = keep_json_mode_instructions and _requests_json_object_format(data.get("text"))

    instruction_parts: list[str] = []
    input_items: list[JsonValue] = []
    hoisted_positions: list[int] = []
    changed = False
    for item in input_value:
        item_mapping = _json_mapping_or_none(item)
        if item_mapping is None:
            input_items.append(item)
            continue
        # Only hoist actual message items (type omitted or "message"). Non-message
        # typed system/developer items (e.g. the Codex responses-lite
        # {"type": "additional_tools", "role": "developer", "tools": [...]} bundle, or
        # any future typed item) carry no instruction content; hoisting used to drop
        # them entirely, so pass them through untouched regardless of role.
        if _is_preserved_non_message_directive(item_mapping):
            input_items.append(item)
            # Still counts as a normalization outcome: directive-only inputs
            # must default top-level ``instructions`` (to "") so the request
            # validates instead of failing on the required field.
            changed = True
            continue
        role = item_mapping.get("role")
        if role == "developer":
            # Upstream accepts developer messages in ``input`` and carries
            # ``input`` forward across ``previous_response_id`` chains, whereas
            # top-level ``instructions`` are per-request and dropped on the
            # next chained turn (issue #2563). Keep developer messages in
            # ``input``; default missing ``instructions`` to "" so the request
            # still validates.
            input_items.append(item)
            if not isinstance(data.get("instructions"), str):
                changed = True
            continue
        if role != "system":
            input_items.append(item)
            continue
        instruction_text, preserved_content = _split_responses_instruction_item_content(item_mapping)
        if keep_json_mentions and _mentions_json(instruction_text):
            # JSON mode only counts a JSON mention inside input messages, not in
            # top-level instructions. Keep this instruction where it is, as a
            # developer message: upstream rejects the system role in input.
            kept_item = dict(item_mapping)
            kept_item["role"] = "developer"
            input_items.append(kept_item)
            changed = True
            continue
        hoisted_positions.append(len(input_items))
        if instruction_text:
            instruction_parts.append(instruction_text)
        if preserved_content is not None:
            preserved_item = dict(item_mapping)
            preserved_item["role"] = "user"
            preserved_item["content"] = preserved_content
            input_items.append(preserved_item)
        changed = True

    if not changed:
        return data, ()

    normalized: MutableJsonObject = dict(data)
    existing_instructions = normalized.get("instructions")
    merged_instructions = _merge_responses_instructions(
        existing_instructions if isinstance(existing_instructions, str) else "",
        instruction_parts,
    )
    normalized["instructions"] = merged_instructions
    normalized["input"] = input_items
    return normalized, tuple(hoisted_positions)


def _normalize_responses_input_instructions(data: JsonValue, *, keep_json_mode_instructions: bool = False) -> JsonValue:
    normalized, _hoisted_positions = _normalize_responses_input_instructions_with_positions(
        data, keep_json_mode_instructions=keep_json_mode_instructions
    )
    return normalized


def _mentions_json(text: str) -> bool:
    return "json" in text.lower()


def _requests_json_object_format(text: JsonValue) -> bool:
    if isinstance(text, ResponsesTextControls):
        return text.format is not None and text.format.type == "json_object"
    text_mapping = _json_mapping_or_none(text)
    if text_mapping is None:
        return False
    text_format = _json_mapping_or_none(text_mapping.get("format"))
    return text_format is not None and text_format.get("type") == "json_object"


def _is_responses_lite_input(input_value: list[JsonValue]) -> bool:
    # Responses Lite requests carry their tool bundle as an input item with
    # type=additional_tools and deliberately place base instructions as a
    # developer message in input (with empty top-level instructions). That
    # shape is exactly what the lite upstream expects, so the instruction
    # lift must leave the whole request untouched.
    return any(
        (mapping := _json_mapping_or_none(item)) is not None and mapping.get("type") == "additional_tools"
        for item in input_value
    )


def responses_input_uses_lite_tools(input_value: JsonValue) -> bool:
    return is_json_list(input_value) and _is_responses_lite_input(input_value)


def _merge_responses_instructions(existing: str, extra_parts: list[str]) -> str:
    extra = "\n".join(part for part in extra_parts if part)
    if not extra:
        return existing
    if existing:
        return f"{existing}\n{extra}"
    return extra


def _split_responses_instruction_item_content(item: Mapping[str, JsonValue]) -> tuple[str, JsonValue | None]:
    content = item.get("content")
    if content is None:
        return "", None
    if isinstance(content, str):
        return content, None
    if is_json_list(content):
        instruction_parts: list[str] = []
        preserved_parts: list[JsonValue] = []
        for part in _json_parts(content):
            text = _responses_instruction_content_text(part)
            if text is not None:
                if text:
                    instruction_parts.append(text)
                continue
            preserved_parts.append(part)
        preserved_content: JsonValue | None = preserved_parts if preserved_parts else None
        return "\n".join(instruction_parts), preserved_content
    text = _responses_instruction_content_text(content)
    if text is not None:
        return text, None
    return "", content


def _responses_instruction_content_text(content: JsonValue) -> str | None:
    if isinstance(content, str):
        return content
    content_mapping = _json_mapping_or_none(content)
    if content_mapping is None:
        return None
    text = content_mapping.get("text")
    return text if isinstance(text, str) else None


def _sanitize_interleaved_reasoning_input_item(item: JsonValue) -> JsonValue | None:
    item_mapping = _json_mapping_or_none(item)
    if item_mapping is None:
        return item

    sanitized_item: MutableJsonObject = {}
    for key, value in item_mapping.items():
        if key in _INTERLEAVED_REASONING_KEYS:
            continue
        if key == "content":
            sanitized_content = _sanitize_interleaved_reasoning_content(value)
            if sanitized_content is None:
                continue
            sanitized_item[key] = sanitized_content
            continue
        sanitized_item[key] = value
    return sanitized_item


def _sanitize_interleaved_reasoning_content(content: JsonValue) -> JsonValue | None:
    if is_json_list(content):
        sanitized_parts: list[JsonValue] = []
        for part in _json_parts(content):
            sanitized_part = _sanitize_interleaved_reasoning_content_part(part)
            if sanitized_part is None:
                continue
            sanitized_parts.append(sanitized_part)
        return sanitized_parts
    content_mapping = _json_mapping_or_none(content)
    if content_mapping is not None:
        return _sanitize_interleaved_reasoning_content_part(content_mapping)
    return content


def _sanitize_interleaved_reasoning_content_part(part: JsonValue) -> JsonValue | None:
    part_mapping = _json_mapping_or_none(part)
    if part_mapping is None:
        return part

    part_type = part_mapping.get("type")
    if isinstance(part_type, str) and part_type in _INTERLEAVED_REASONING_PART_TYPES:
        return None

    sanitized_part = dict(part_mapping)
    for key in _INTERLEAVED_REASONING_KEYS:
        sanitized_part.pop(key, None)
    return sanitized_part


def _normalize_role_input_item(value: JsonValue) -> JsonValue:
    value_mapping = _json_mapping_or_none(value)
    if value_mapping is None:
        return value
    role = value_mapping.get("role")
    if role == "assistant":
        return _normalize_assistant_input_item(value_mapping)
    if role == "tool":
        return _normalize_tool_input_item(value_mapping)
    return value


def _normalize_tool_input_item(value: Mapping[str, JsonValue]) -> JsonValue:
    tool_call_id = value.get("tool_call_id")
    tool_call_id_camel = value.get("toolCallId")
    call_id = value.get("call_id")
    resolved_call_id = tool_call_id if isinstance(tool_call_id, str) and tool_call_id else None
    if resolved_call_id is None and isinstance(tool_call_id_camel, str) and tool_call_id_camel:
        resolved_call_id = tool_call_id_camel
    if resolved_call_id is None and isinstance(call_id, str) and call_id:
        resolved_call_id = call_id
    if not isinstance(resolved_call_id, str) or not resolved_call_id:
        raise ValueError("tool input items must include 'tool_call_id'")
    output = value.get("output")
    output_value = output if output is not None else value.get("content")
    normalized: dict[str, JsonValue] = {
        "type": "function_call_output",
        "call_id": resolved_call_id,
        "output": _normalize_tool_output_value(output_value),
    }
    item_id = value.get("id")
    if isinstance(item_id, str):
        normalized["id"] = item_id
    return normalized


def _normalize_tool_output_value(content: JsonValue) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if is_json_list(content):
        parts: list[str] = []
        for part in _json_parts(content):
            if isinstance(part, str):
                parts.append(part)
                continue
            extracted = _extract_text_content_part(part, _TOOL_TEXT_PART_TYPES)
            if extracted is not None:
                parts.append(extracted)
        if parts:
            return "".join(parts)
        return json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    if is_json_mapping(content):
        extracted = _extract_text_content_part(content, _TOOL_TEXT_PART_TYPES)
        if extracted is not None:
            return extracted
        return json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    return str(content)


def _normalize_assistant_input_item(value: Mapping[str, JsonValue]) -> JsonValue:
    content = value.get("content")
    normalized_content = _normalize_assistant_content(content)
    if normalized_content == content:
        return value
    updated = dict(value)
    updated["content"] = normalized_content
    return updated


def _normalize_assistant_content(content: JsonValue) -> JsonValue:
    if content is None:
        return None
    if isinstance(content, str):
        return cast(JsonValue, [{"type": "output_text", "text": content}])
    if is_json_list(content):
        return cast(JsonValue, [_normalize_assistant_content_part(part) for part in _json_parts(content)])
    content_mapping = _json_mapping_or_none(content)
    if content_mapping is not None:
        return [_normalize_assistant_content_part(content_mapping)]
    return content


def _normalize_assistant_content_part(part: JsonValue) -> JsonValue:
    if isinstance(part, str):
        return {"type": "output_text", "text": part}
    if not is_json_mapping(part):
        return part
    text = _extract_text_content_part(part, _ASSISTANT_TEXT_PART_TYPES)
    if text is not None:
        return {"type": "output_text", "text": text}
    return part


def _extract_text_content_part(part: JsonValue, allowed_types: frozenset[str]) -> str | None:
    part_mapping = _json_mapping_or_none(part)
    if part_mapping is None:
        return None
    part_type = part_mapping.get("type")
    text = part_mapping.get("text")
    if ((isinstance(part_type, str) and part_type in allowed_types) or part_type is None) and isinstance(text, str):
        return text
    refusal = part_mapping.get("refusal")
    if isinstance(part_type, str) and part_type == "refusal" and isinstance(refusal, str):
        return refusal
    return None


def _json_list_or_none(value: JsonValue) -> list[JsonValue] | None:
    if not is_json_list(value):
        return None
    return value


class ResponsesReasoning(BaseModel):
    model_config = ConfigDict(extra="allow")

    effort: str | None = None
    summary: str | None = None


class ResponsesTextFormat(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True, serialize_by_alias=True)

    type: str | None = None
    strict: bool | None = None
    schema_: PassthroughJsonValue = Field(default=None, alias="schema")
    name: str | None = None

    @field_validator("schema_")
    @classmethod
    def _validate_schema_depth(cls, value: JsonValue) -> JsonValue:
        validate_passthrough_depth(value)
        return value


class ResponsesTextControls(BaseModel):
    model_config = ConfigDict(extra="allow")

    verbosity: str | None = None
    format: ResponsesTextFormat | None = None


class ResponsesRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    _codex_lb_client_reasoning_effort: str | None = PrivateAttr(default=None)
    _codex_lb_context_ciphertexts: set[str] = PrivateAttr(default_factory=set)
    _codex_lb_request_reasoning_effort: str | None = PrivateAttr(default=None)
    _codex_lb_configuration_update_effort: str | None = PrivateAttr(default=None)
    _codex_lb_provider_reasoning_effort_materialized: bool = PrivateAttr(default=False)
    _codex_lb_turn_state_owner_account_id: str | None = PrivateAttr(default=None)
    _codex_lb_turn_state_owner_lookup_completed: bool = PrivateAttr(default=False)
    _codex_lb_turn_state_owner_required: bool = PrivateAttr(default=False)
    _codex_lb_hoisted_instruction_positions: tuple[int, ...] = PrivateAttr(default=())
    _codex_lb_raw_tool_output_ids: dict[int, JsonValue] = PrivateAttr(default_factory=dict)
    _codex_lb_raw_tool_output_input_ref: list[JsonValue] | None = PrivateAttr(default=None)

    @model_validator(mode="wrap")
    @classmethod
    def _move_input_instruction_messages(
        cls,
        data: Any,
        handler: ModelWrapValidatorHandler["ResponsesRequest"],
    ) -> "ResponsesRequest":
        if isinstance(data, cls):
            request = handler(data)
            request._codex_lb_hoisted_instruction_positions = data._codex_lb_hoisted_instruction_positions
            if (
                data._codex_lb_raw_tool_output_ids
                and data.input is data._codex_lb_raw_tool_output_input_ref
                and isinstance(request.input, list)
                and len(request.input) == len(data.input)
            ):
                request._codex_lb_raw_tool_output_ids = dict(data._codex_lb_raw_tool_output_ids)
                request._codex_lb_raw_tool_output_input_ref = request.input
            return request
        # Compact requests drop ``text`` before upstream, so only this request
        # type can carry JSON mode.
        normalized_data, hoisted_positions = _normalize_responses_input_instructions_with_positions(
            cast(JsonValue, data), keep_json_mode_instructions=True
        )
        raw_tool_output_ids: dict[int, JsonValue] = {}
        if is_json_mapping(normalized_data):
            input_value = normalized_data.get("input")
            if is_json_list(input_value):
                raw_tool_output_ids = _extract_non_string_tool_output_ids(input_value)
        request = handler(normalized_data)
        if hoisted_positions:
            request._codex_lb_hoisted_instruction_positions = hoisted_positions
        if raw_tool_output_ids and isinstance(request.input, list):
            request._codex_lb_raw_tool_output_ids = raw_tool_output_ids
            request._codex_lb_raw_tool_output_input_ref = request.input
        return request

    model: str = Field(min_length=1)
    instructions: str
    input: PassthroughJsonValue
    tools: PassthroughJsonList = Field(default_factory=list)
    tool_choice: str | JsonObject | None = None
    parallel_tool_calls: bool | None = None
    reasoning: ResponsesReasoning | None = None
    store: bool = False
    stream: bool | None = None
    include: list[str] = Field(default_factory=list)
    service_tier: str | None = None
    conversation: str | None = None
    previous_response_id: str | None = None
    truncation: str | None = None
    prompt_cache_key: str | None = None
    text: ResponsesTextControls | None = None

    @field_validator("input")
    @classmethod
    def _validate_input_type(cls, value: JsonValue) -> JsonValue:
        # ``input_file`` content items with a ``file_id`` are now allowed
        # and forwarded verbatim. They reference uploads registered via
        # ``POST /backend-api/files`` (see the file upload protocol),
        # which lets large attachments bypass the 16 MiB websocket
        # ceiling on `/responses`.
        if isinstance(value, str):
            normalized = _normalize_input_text(value)
            return _sanitize_input_items(normalized)
        if is_json_list(value):
            validate_passthrough_depth(value)
            return _sanitize_input_items(value)
        raise ValueError("input must be a string or array")

    @field_validator("include")
    @classmethod
    def _validate_include(cls, value: list[str]) -> list[str]:
        for entry in value:
            if entry not in _RESPONSES_INCLUDE_ALLOWLIST:
                raise ValueError(f"Unsupported include value: {entry}")
        return value

    @field_validator("truncation")
    @classmethod
    def _validate_truncation(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if value not in {"auto", "disabled"}:
            raise ValueError("truncation must be 'auto' or 'disabled'")
        return value

    @field_validator("store")
    @classmethod
    def _ensure_store_false(cls, value: bool | None) -> bool:
        return False

    @field_validator("previous_response_id")
    @classmethod
    def _normalize_previous_response_id(cls, value: str | None) -> str | None:
        if value is None:
            return value
        stripped = value.strip()
        return stripped or None

    @field_validator("tools")
    @classmethod
    def _validate_tools(cls, value: list[JsonValue]) -> list[JsonValue]:
        validated = validate_tool_types(value, allow_builtin_tools=True)
        validate_passthrough_depth(validated)
        return validated

    @field_validator("tool_choice")
    @classmethod
    def _normalize_tool_choice_field(cls, value: JsonValue | None) -> JsonValue | None:
        return normalize_tool_choice(value)

    @field_validator("service_tier")
    @classmethod
    def _normalize_service_tier_field(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = _normalize_service_tier_alias_value(value)
        return normalized if isinstance(normalized, str) else value

    @model_validator(mode="after")
    def _validate_conversation(self) -> "ResponsesRequest":
        if self.conversation and self.previous_response_id:
            raise ValueError("Provide either 'conversation' or 'previous_response_id', not both.")
        return self

    def model_dump_for_forwarding(self) -> MutableJsonObject:
        """Dump the request for re-serialization onto another wire.

        Like ``model_dump(mode="json", exclude_none=True)`` but without
        synthesizing fields the client never sent. Used by every path that
        forwards this request as a JSON body — the multi-instance owner
        forward (``HTTPBridgeOwnerClient``) and model-source Responses
        egress — so that field omission survives the hop and the receiving
        side does not re-mark ``tools`` as explicitly set.
        """
        payload: MutableJsonObject = self.model_dump(mode="json", exclude_none=True)
        if "tools" not in self.model_fields_set:
            # ``tools`` is declared with ``default_factory=list``, so
            # ``model_dump(exclude_none=True)`` synthesizes an explicit
            # ``"tools": []`` even when the client omitted the field. Codex
            # Responses-Lite clients omit top-level ``tools`` entirely (the
            # bundle rides in the ``additional_tools`` input item), and models
            # with reserved model tools (e.g. ``collaboration.spawn_agent`` on
            # gpt-5.6 ``multi_agent_version: v2``) reject any explicit
            # ``tools`` param that cannot match the reserved schema. Only
            # forward the field when the client actually sent it — including
            # an explicit client-sent ``[]``. See issue #1184.
            payload.pop("tools", None)
        return payload

    def to_payload(self) -> JsonObject:
        payload = _strip_unsupported_fields(self.model_dump_for_forwarding())
        _normalize_compaction_trigger_singleton(payload)
        return payload

    def replay_safety_input(self) -> JsonValue:
        """Return ``input`` with raw non-string tool-role ``id`` evidence restored for replay guards."""
        if (
            not self._codex_lb_raw_tool_output_ids
            or not isinstance(self.input, list)
            or self.input is not self._codex_lb_raw_tool_output_input_ref
        ):
            return self.input
        items = list(self.input)
        for index, raw_id in self._codex_lb_raw_tool_output_ids.items():
            if 0 <= index < len(items):
                item_mapping = _json_mapping_or_none(items[index])
                if item_mapping is not None:
                    updated = dict(item_mapping)
                    updated["id"] = raw_id
                    items[index] = updated
        return items

    def to_replay_safety_payload(self) -> JsonObject:
        payload = _strip_unsupported_fields(
            self.model_dump_for_forwarding(),
            strip_replayed_tool_call_namespaces=False,
        )
        if (
            self._codex_lb_raw_tool_output_ids
            and isinstance(self.input, list)
            and self.input is self._codex_lb_raw_tool_output_input_ref
        ):
            payload["input"] = self.replay_safety_input()
        return project_verified_context_outputs(payload, self._codex_lb_context_ciphertexts)


def project_verified_context_outputs(payload: JsonObject, trusted_ciphertexts: set[str]) -> JsonObject:
    # Only authenticated context-tool outputs issued by this proxy are
    # transferable. Native reasoning and all unknown ciphertext stay fenced.
    input_value = payload.get("input")
    if trusted_ciphertexts and isinstance(input_value, list):
        projected_items: list[JsonValue] | None = None
        for item_index, item in enumerate(input_value):
            if not isinstance(item, dict) or item.get("type") != "function_call_output":
                continue
            output = item.get("output")
            if not isinstance(output, list):
                continue
            projected_output: list[JsonValue] | None = None
            for index, part in enumerate(output):
                if not isinstance(part, dict) or set(part) != {"type", "encrypted_content"}:
                    continue
                ciphertext = part.get("encrypted_content")
                if part.get("type") == "encrypted_content" and isinstance(ciphertext, str):
                    if hashlib.sha256(ciphertext.encode()).hexdigest() in trusted_ciphertexts:
                        if projected_output is None:
                            projected_output = list(output)
                        projected_output[index] = {"type": "input_text", "text": "Verified context tool output"}
            if projected_output is not None:
                if projected_items is None:
                    projected_items = list(input_value)
                projected_items[item_index] = {**item, "output": projected_output}
        if projected_items is not None:
            payload = {**payload, "input": projected_items}
    return payload


class ResponsesCompactRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    _codex_lb_client_reasoning_effort: str | None = PrivateAttr(default=None)
    _codex_lb_context_ciphertexts: set[str] = PrivateAttr(default_factory=set)
    _codex_lb_request_reasoning_effort: str | None = PrivateAttr(default=None)
    _codex_lb_configuration_update_effort: str | None = PrivateAttr(default=None)

    @model_validator(mode="before")
    @classmethod
    def _move_input_instruction_messages(cls, data: JsonValue) -> JsonValue:
        return _normalize_responses_input_instructions(data)

    model: str = Field(min_length=1)
    instructions: str
    input: PassthroughJsonValue
    reasoning: ResponsesReasoning | None = None
    store: bool = False
    service_tier: str | None = None
    prompt_cache_key: str | None = None

    @field_validator("input")
    @classmethod
    def _validate_input_type(cls, value: JsonValue) -> JsonValue:
        # ``input_file`` content items with a ``file_id`` are forwarded
        # verbatim; see ``ResponsesRequest._validate_input_type``.
        if isinstance(value, str):
            normalized = _normalize_input_text(value)
            return _sanitize_input_items(normalized)
        if is_json_list(value):
            validate_passthrough_depth(value)
            return _sanitize_input_items(value)
        raise ValueError("input must be a string or array")

    @model_validator(mode="before")
    @classmethod
    def _normalize_service_tier_aliases_before_validation(cls, data: JsonValue) -> JsonValue:
        if not is_json_mapping(data):
            return data
        normalized = dict(data)
        service_tier = normalized.get("service_tier")
        normalized_service_tier = _normalize_service_tier_alias_value(service_tier)
        if isinstance(normalized_service_tier, str):
            normalized["service_tier"] = normalized_service_tier
        return normalized

    @field_validator("store")
    @classmethod
    def _ensure_store_false(cls, value: bool) -> bool:
        return False

    def to_payload(self) -> JsonObject:
        payload: MutableJsonObject = self.model_dump(mode="json", exclude_none=True)
        return _strip_compact_unsupported_fields(payload)


_UNSUPPORTED_UPSTREAM_FIELDS = {
    "max_output_tokens",
    "metadata",
    "prompt_cache_retention",
    "safety_identifier",
    "temperature",
    "top_p",
    "truncation",
    "user",
}


def responses_request_has_explicit_prompt_cache_controls(payload: ResponsesRequest) -> bool:
    extra = payload.model_extra
    if isinstance(extra, dict) and "prompt_cache_options" in extra:
        return True
    return _contains_explicit_prompt_cache_breakpoint(payload.input)


def _contains_explicit_prompt_cache_breakpoint(value: JsonValue) -> bool:
    if isinstance(value, list):
        return any(_contains_explicit_prompt_cache_breakpoint(item) for item in value)
    if not isinstance(value, dict):
        return False
    value_type = value.get("type")
    if (
        isinstance(value_type, str)
        and value_type in _EXPLICIT_PROMPT_CACHE_CONTENT_TYPES
        and "prompt_cache_breakpoint" in value
    ):
        return True
    return any(_contains_explicit_prompt_cache_breakpoint(child) for child in value.values())


def _strip_subscription_prompt_cache_controls(payload: MutableJsonObject) -> None:
    payload.pop("prompt_cache_options", None)
    _strip_subscription_prompt_cache_breakpoints(payload.get("input"))


def _strip_subscription_prompt_cache_breakpoints(value: JsonValue | None) -> None:
    if isinstance(value, list):
        for item in value:
            _strip_subscription_prompt_cache_breakpoints(item)
        return
    if not isinstance(value, dict):
        return
    value_type = value.get("type")
    if isinstance(value_type, str) and value_type in _EXPLICIT_PROMPT_CACHE_CONTENT_TYPES:
        value.pop("prompt_cache_breakpoint", None)
    for child in value.values():
        _strip_subscription_prompt_cache_breakpoints(child)


def strip_replayed_tool_call_namespaces_from_payload(payload: MutableJsonObject) -> None:
    input_value = payload.get("input")
    if not is_json_list(input_value):
        return
    normalized_items: list[JsonValue] = []
    changed = False
    for item in input_value:
        if not is_json_mapping(item):
            normalized_items.append(item)
            continue
        item_type = item.get("type")
        if isinstance(item_type, str) and item_type in _TOOL_CALL_ITEM_TYPES and "namespace" in item:
            normalized_item = dict(item)
            normalized_item.pop("namespace")
            normalized_items.append(normalized_item)
            changed = True
        else:
            normalized_items.append(item)
    if changed:
        payload["input"] = normalized_items


_POISONED_LOCAL_COMPACT_FALLBACK_TEXT = "Local compact fallback preserved the latest encrypted reasoning state."
_MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS = 100_000
_COMPACT_UPSTREAM_HEAD_ESTIMATED_TOKENS = 12_000
_ESTIMATED_CHARS_PER_TOKEN = 4
_COMPACT_OMITTED_INLINE_IMAGE_TEXT = (
    "[compact trim] Omitted inline image bytes that were already observed before compaction"
)


def normalize_configuration_update_wire_reasoning_efforts(
    input_value: JsonValue | None,
) -> list[JsonValue] | None:
    """Return a copy of ``input_value`` with ``configuration_update`` ``persistent`` efforts mapped to ``disabled``.

    Returns ``None`` when no item required normalization so callers avoid
    unnecessary copies and leave existing ``"disabled"`` entries untouched.
    """
    if not is_json_list(input_value):
        return None
    normalized_items: list[JsonValue] | None = None
    for index, item in enumerate(input_value):
        if not is_json_mapping(item) or item.get("type") != "configuration_update":
            continue
        item_reasoning = item.get("reasoning")
        if not is_json_mapping(item_reasoning):
            continue
        item_effort = item_reasoning.get("effort")
        if not isinstance(item_effort, str) or item_effort.strip().lower() != "persistent":
            continue
        if normalized_items is None:
            normalized_items = list(input_value)
        copied_reasoning = dict(item_reasoning)
        copied_reasoning["effort"] = "disabled"
        copied_item = dict(item)
        copied_item["reasoning"] = copied_reasoning
        normalized_items[index] = copied_item
    return normalized_items


def normalize_configuration_update_wire_reasoning_efforts_in_payload(
    payload: MutableJsonObject,
) -> None:
    """Normalize ``configuration_update`` ``persistent`` efforts to ``disabled`` on an outbound payload copy."""
    normalized_input = normalize_configuration_update_wire_reasoning_efforts(payload.get("input"))
    if normalized_input is not None:
        payload["input"] = normalized_input


def _strip_unsupported_fields(
    payload: MutableJsonObject,
    *,
    strip_replayed_tool_call_namespaces: bool = True,
) -> MutableJsonObject:
    _normalize_openai_compatible_aliases(payload)
    _normalize_service_tier_aliases(payload)
    _strip_subscription_prompt_cache_controls(payload)
    _sanitize_interleaved_reasoning_input(payload)
    normalize_configuration_update_wire_reasoning_efforts_in_payload(payload)
    _strip_poisoned_local_compact_fallback_items(payload)
    if strip_replayed_tool_call_namespaces:
        strip_replayed_tool_call_namespaces_from_payload(payload)
    # ``tools`` is deliberately NOT canonicalized here: the wire payload must
    # forward client tool entries byte-preserved (array order, key order, and
    # unknown keys untouched) so reserved model tools survive upstream
    # byte/structural-equality checks. Order-insensitive canonicalization is
    # cache-affinity/observability-only; see ``canonicalized_tools``.
    for key in _UNSUPPORTED_UPSTREAM_FIELDS:
        payload.pop(key, None)
    return payload


def _strip_poisoned_local_compact_fallback_items(payload: MutableJsonObject) -> None:
    input_value = payload.get("input")
    if not is_json_list(input_value):
        return

    input_items = input_value
    kept: list[JsonValue] = []
    skip_next_poison_compaction = False
    changed = False
    for item in input_items:
        if skip_next_poison_compaction and is_json_mapping(item) and item.get("type") == "compaction":
            encrypted_content = item.get("encrypted_content")
            if isinstance(encrypted_content, str) and encrypted_content:
                skip_next_poison_compaction = False
                changed = True
                continue
        skip_next_poison_compaction = False

        if _is_poisoned_local_compact_fallback_message(item):
            skip_next_poison_compaction = True
            changed = True
            continue

        kept.append(item)

    if changed:
        payload["input"] = kept


def _is_poisoned_local_compact_fallback_message(item: JsonValue) -> bool:
    if not is_json_mapping(item):
        return False
    if item.get("type") != "message" or item.get("role") != "assistant":
        return False
    content = item.get("content")
    if not is_json_list(content):
        return False
    for part in content:
        if not is_json_mapping(part):
            continue
        if part.get("text") == _POISONED_LOCAL_COMPACT_FALLBACK_TEXT:
            return True
    return False


def canonicalized_tools(tools: list[JsonValue]) -> list[JsonValue]:
    """Return an order- and key-order-insensitive canonical form of ``tools``.

    Used only for prompt-cache affinity/observability hashing (change #228):
    two requests that differ solely in tool array order or object key order
    hash identically. The result MUST NOT feed the upstream wire payload —
    outgoing requests forward the client's tool entries byte-preserved (see
    issue #1184). Array values (e.g. ``parameters.required``) are never
    reordered; only mapping keys are sorted.
    """
    sorted_tools = sorted(tools, key=_tool_sort_key)
    return [_sort_keys_recursive(t) for t in sorted_tools]


def _tool_sort_key(tool: JsonValue) -> str:
    if not is_json_mapping(tool):
        return ""
    tool_map = tool
    name = tool_map.get("name")
    if isinstance(name, str):
        return name
    func = tool_map.get("function")
    if is_json_mapping(func):
        func_name = func.get("name")
        if isinstance(func_name, str):
            return func_name
    return ""


def _sort_keys_recursive(value: JsonValue) -> JsonValue:
    if is_json_mapping(value):
        mapping = value
        return {k: _sort_keys_recursive(v) for k, v in sorted(mapping.items())}
    if is_json_list(value):
        return [_sort_keys_recursive(item) for item in value]
    return value


def _strip_compact_unsupported_fields(payload: MutableJsonObject) -> MutableJsonObject:
    payload = _strip_unsupported_fields(payload)
    normalized_payload = _normalize_responses_input_instructions(payload)
    if is_json_mapping(normalized_payload):
        payload = dict(normalized_payload)
    _trim_compact_input_for_upstream(payload)
    _normalize_compaction_trigger_singleton(payload)
    payload.pop("store", None)
    payload.pop("text", None)
    payload.pop("tools", None)
    payload.pop("tool_choice", None)
    payload.pop("client_metadata", None)
    payload["parallel_tool_calls"] = False
    return payload


def _normalize_compaction_trigger_singleton(payload: MutableJsonObject) -> None:
    input_value = payload.get("input")
    if not is_json_list(input_value) or not input_value:
        return

    trigger_items = [item for item in input_value if is_json_mapping(item) and item.get("type") == "compaction_trigger"]
    if not trigger_items:
        return

    payload["input"] = [
        item for item in input_value if not (is_json_mapping(item) and item.get("type") == "compaction_trigger")
    ]
    cast(list[JsonValue], payload["input"]).append({"type": "compaction_trigger"})


def _trim_compact_input_for_upstream(payload: MutableJsonObject) -> None:
    input_value = payload.get("input")
    if not is_json_list(input_value):
        return
    total_tokens = _estimated_json_tokens(input_value)
    if total_tokens <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS:
        return

    has_continuity_anchor = _compact_has_continuity_anchor(payload)
    losslessly_trimmed_input = _compact_losslessly_trim_input(
        input_value,
        has_continuity_anchor=has_continuity_anchor,
    )
    if losslessly_trimmed_input is not None:
        payload["input"] = losslessly_trimmed_input
        return

    token_counts = [_estimated_json_array_item_tokens(item) for item in input_value]
    required_indices = _compact_required_indices(
        input_value,
        token_counts,
        has_continuity_anchor=has_continuity_anchor,
    )
    required_input = _compact_trimmed_input_with_markers(input_value, token_counts, required_indices)
    if _estimated_json_tokens(required_input) <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS:
        payload["input"] = required_input
        return
    rewritten_input, images_elided = _compact_elide_required_tool_output_images(
        input_value,
        required_indices=required_indices,
    )
    if images_elided:
        input_value = rewritten_input
        payload["input"] = input_value
        if _estimated_json_tokens(input_value) <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS:
            return
        losslessly_trimmed_input = _compact_losslessly_trim_input(
            input_value,
            has_continuity_anchor=has_continuity_anchor,
        )
        if losslessly_trimmed_input is not None:
            payload["input"] = losslessly_trimmed_input
            return
    message = (
        "Compact input exceeds the upstream size limit and cannot be trimmed without removing required state anchors."
    )
    hosted_screenshots = hosted_computer_screenshot_count(input_value[index] for index in sorted(required_indices))
    if hosted_screenshots:
        note = hosted_computer_screenshot_note(hosted_screenshots, slimmer="compaction")
        message = f"{message} {note}"
    raise ClientPayloadError(
        message,
        param="input",
        code="responses_compact_input_too_large",
    )


def _compact_losslessly_trim_input(
    input_value: list[JsonValue],
    *,
    has_continuity_anchor: bool = False,
) -> list[JsonValue] | None:
    """Return a budget-fitting context selection without changing any retained bytes."""

    token_counts = [_estimated_json_array_item_tokens(item) for item in input_value]
    head_count = _compact_trim_prefix_count(token_counts)
    state_anchor_indices = _compact_state_anchor_indices(input_value)
    marker_tokens = _estimated_json_array_item_tokens(_compact_trim_marker(omitted_items=0, omitted_tokens=0))
    side_effect_indices = _compact_side_effect_anchor_indices(input_value)
    unusable_side_effect_indices = {
        index
        for index, item in enumerate(input_value)
        if is_json_mapping(item)
        and _compact_item_is_side_effect_anchor(item)
        and (not isinstance(item.get("call_id"), str) or not item["call_id"])
    }
    side_effect_indices = _compact_reconciled_tool_call_indices(
        input_value,
        side_effect_indices,
        token_counts=token_counts,
        token_budget=sum(token_counts),
    )
    required_indices = _compact_required_indices(
        input_value,
        token_counts,
        preserved_indices=state_anchor_indices,
        has_continuity_anchor=has_continuity_anchor,
    )
    if required_indices & unusable_side_effect_indices:
        raise ClientPayloadError(
            "Compact input cannot retain a required side-effect call without a usable call_id.",
            param="input",
            code="responses_compact_input_too_large",
        )
    required_input = _compact_trimmed_input_with_markers(input_value, token_counts, required_indices)
    if _estimated_json_tokens(required_input) > _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS:
        return None
    wire_budget = max(0, _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS - marker_tokens)
    side_effect_indices &= _compact_reconciled_tool_call_indices(
        input_value,
        required_indices | side_effect_indices,
        token_counts=token_counts,
        token_budget=wire_budget,
        required_indices=required_indices,
    )
    selected_indices = set(state_anchor_indices)
    selected_indices.update(side_effect_indices)
    selected_indices.update(range(head_count))
    selected_tokens = sum(token_counts[index] for index in selected_indices)
    tail_budget = max(0, _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS - selected_tokens - marker_tokens)
    selected_indices.update(
        _compact_trim_suffix_indices(
            token_counts,
            selected_indices=selected_indices,
            start_index=head_count,
            token_budget=tail_budget,
        )
    )
    selected_indices.update(required_indices)
    if has_continuity_anchor:
        _compact_discard_consumed_continuity_output_pairs(
            input_value,
            selected_indices=selected_indices,
            required_indices=required_indices,
        )
    selected_indices.difference_update(unusable_side_effect_indices)
    selected_indices = _compact_reconciled_tool_call_indices(
        input_value,
        selected_indices,
        token_counts=token_counts,
        token_budget=max(0, _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS - marker_tokens),
        required_indices=required_indices | side_effect_indices,
    )
    selected_indices = _compact_fit_selected_indices_to_wire_budget(
        input_value,
        token_counts,
        selected_indices=selected_indices,
        required_indices=required_indices,
        priority_indices=side_effect_indices,
    )
    trimmed_input = (
        input_value
        if len(selected_indices) == len(input_value)
        else _compact_trimmed_input_with_markers(input_value, token_counts, selected_indices)
    )
    trimmed_tokens = _estimated_json_tokens(trimmed_input)
    if trimmed_tokens > _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS:
        return None
    return trimmed_input


def _compact_required_indices(
    input_value: list[JsonValue],
    token_counts: list[int],
    *,
    preserved_indices: set[int] | None = None,
    has_continuity_anchor: bool = False,
) -> set[int]:
    if preserved_indices is None:
        preserved_indices = _compact_state_anchor_indices(input_value)
    required_indices = _compact_reconciled_tool_call_indices(
        input_value,
        preserved_indices,
        token_counts=token_counts,
        token_budget=sum(token_counts),
        required_indices=preserved_indices,
    )
    terminal_indices, terminal_is_required, reconcile_terminal_pairs = _compact_terminal_required_indices(
        input_value,
        token_counts=token_counts,
        has_continuity_anchor=has_continuity_anchor,
    )
    if terminal_indices:
        prospective_required_indices = required_indices | terminal_indices
        if reconcile_terminal_pairs:
            prospective_required_indices = _compact_reconciled_tool_call_indices(
                input_value,
                prospective_required_indices,
                token_counts=token_counts,
                token_budget=sum(token_counts),
                required_indices=prospective_required_indices,
            )
        prospective_required_input = _compact_trimmed_input_with_markers(
            input_value,
            token_counts,
            prospective_required_indices,
        )
        if terminal_is_required or (
            _estimated_json_tokens(prospective_required_input) <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS
        ):
            required_indices = prospective_required_indices
    return required_indices


def _compact_has_continuity_anchor(payload: Mapping[str, JsonValue]) -> bool:
    return any(
        isinstance(payload.get(field), str) and bool(cast(str, payload[field]).strip())
        for field in ("previous_response_id", "conversation")
    )


def _compact_discard_consumed_continuity_output_pairs(
    input_value: list[JsonValue],
    *,
    selected_indices: set[int],
    required_indices: set[int],
) -> None:
    if not input_value:
        return
    latest_index = len(input_value) - 1
    latest_mapping = _json_mapping_or_none(input_value[latest_index])
    latest_type = latest_mapping.get("type") if latest_mapping is not None else None
    if latest_type == "compaction_trigger":
        if latest_index == 0:
            return
        latest_index -= 1
        latest_mapping = _json_mapping_or_none(input_value[latest_index])
        latest_type = latest_mapping.get("type") if latest_mapping is not None else None
    if (
        latest_mapping is None
        or not isinstance(latest_type, str)
        or latest_type not in _COMPACT_TOOL_CALL_OUTPUT_ITEM_TYPES
        or _compact_matching_tool_call_index(input_value, latest_index) is not None
    ):
        return
    latest_call_id = latest_mapping.get("call_id")
    matching_call_type = _COMPACT_TOOL_CALL_TYPE_BY_OUTPUT_TYPE.get(latest_type)
    selected_indices.difference_update(
        index
        for index, item in enumerate(input_value[:latest_index])
        if is_json_mapping(item)
        and item.get("call_id") == latest_call_id
        and item.get("type") in {latest_type, matching_call_type}
        and index not in required_indices
    )


def _compact_terminal_required_indices(
    input_value: list[JsonValue],
    *,
    token_counts: list[int],
    has_continuity_anchor: bool,
) -> tuple[set[int], bool, bool]:
    """Return terminal context and whether it must remain even when oversized."""

    if not input_value:
        return set(), False, False

    latest_index = len(input_value) - 1
    latest_mapping = _json_mapping_or_none(input_value[latest_index])
    latest_type = latest_mapping.get("type") if latest_mapping is not None else None
    terminal_trigger_indices: set[int] = set()
    if latest_type == "compaction_trigger":
        terminal_trigger_indices.add(latest_index)
        if latest_index == 0:
            return terminal_trigger_indices, True, False
        latest_index -= 1
        latest_mapping = _json_mapping_or_none(input_value[latest_index])
        latest_type = latest_mapping.get("type") if latest_mapping is not None else None

    def with_terminal_trigger(indices: set[int]) -> set[int]:
        return indices | terminal_trigger_indices

    if latest_type not in _COMPACT_TOOL_CALL_ITEM_TYPES | _COMPACT_TOOL_CALL_OUTPUT_ITEM_TYPES:
        return with_terminal_trigger({latest_index}), True, False
    if latest_mapping is not None and _compact_item_is_state_anchor(latest_mapping):
        terminal_indices = _compact_required_terminal_indices(input_value, latest_index, token_counts)
        return with_terminal_trigger(terminal_indices), True, True
    if latest_mapping is not None and _compact_item_has_elidable_inline_image(latest_mapping):
        terminal_indices = _compact_required_terminal_indices(input_value, latest_index, token_counts)
        return with_terminal_trigger(terminal_indices), True, True
    matching_call_index = _compact_matching_tool_call_index(input_value, latest_index)
    if latest_mapping is not None and _compact_terminal_item_is_side_effect(
        input_value,
        latest_index,
        matching_call_index=matching_call_index,
    ):
        terminal_indices = _compact_required_terminal_indices(input_value, latest_index, token_counts)
        return with_terminal_trigger(terminal_indices), True, True
    if latest_type in _COMPACT_TOOL_CALL_OUTPUT_ITEM_TYPES and has_continuity_anchor and matching_call_index is None:
        return with_terminal_trigger({latest_index}), True, False
    if latest_type in _COMPACT_TOOL_CALL_ITEM_TYPES:
        terminal_indices = _compact_required_terminal_indices(input_value, latest_index, token_counts)
        return with_terminal_trigger(terminal_indices), True, True

    if terminal_trigger_indices:
        # The trigger is the only mandatory suffix sentinel. An ordinary
        # matched tool pair immediately before it remains best-effort context
        # and may be dropped when other anchors consume the wire budget.
        return terminal_trigger_indices, True, False

    paired_tail = _compact_reconciled_tool_call_indices(
        input_value,
        with_terminal_trigger({latest_index}),
        token_counts=token_counts,
        token_budget=_MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS,
    )
    if latest_index in paired_tail:
        return paired_tail, False, False
    return terminal_trigger_indices, bool(terminal_trigger_indices), False


def _compact_item_has_elidable_inline_image(item: JsonValue) -> bool:
    _, changed = _compact_elide_inline_images(item)
    return changed


def _compact_matching_tool_call_index(input_value: list[JsonValue], output_index: int) -> int | None:
    output = _json_mapping_or_none(input_value[output_index])
    if output is None:
        return None
    call_id = output.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return None
    output_type = output.get("type")
    expected_call_type = (
        _COMPACT_TOOL_CALL_TYPE_BY_OUTPUT_TYPE.get(output_type) if isinstance(output_type, str) else None
    )
    if expected_call_type is None:
        return None
    unmatched_call_indices: list[int] = []
    for index in range(output_index):
        item = _json_mapping_or_none(input_value[index])
        if item is None or item.get("call_id") != call_id:
            continue
        if item.get("type") == expected_call_type:
            unmatched_call_indices.append(index)
        elif item.get("type") == output_type and unmatched_call_indices:
            unmatched_call_indices.pop()
    return unmatched_call_indices[-1] if unmatched_call_indices else None


def _compact_terminal_item_is_side_effect(
    input_value: list[JsonValue],
    index: int,
    *,
    matching_call_index: int | None,
) -> bool:
    item = _json_mapping_or_none(input_value[index])
    if item is None:
        return False
    if item.get("type") in _COMPACT_SIDE_EFFECT_TOOL_ITEM_TYPES or _compact_item_is_side_effect_anchor(item):
        return True
    if matching_call_index is None:
        return False
    matching_call = _json_mapping_or_none(input_value[matching_call_index])
    return matching_call is not None and (
        matching_call.get("type") in _COMPACT_SIDE_EFFECT_TOOL_ITEM_TYPES
        or _compact_item_is_side_effect_anchor(matching_call)
    )


def _compact_required_terminal_indices(
    input_value: list[JsonValue],
    latest_index: int,
    token_counts: list[int],
) -> set[int]:
    return _compact_reconciled_tool_call_indices(
        input_value,
        {latest_index},
        token_counts=token_counts,
        token_budget=sum(token_counts),
        required_indices={latest_index},
    )


def _compact_elide_required_tool_output_images(
    input_value: list[JsonValue],
    *,
    required_indices: set[int],
) -> tuple[list[JsonValue], bool]:
    rewritten: list[JsonValue] = []
    changed = False
    for index, item in enumerate(input_value):
        if (
            index in required_indices
            and is_json_mapping(item)
            and item.get("type") in _COMPACT_TOOL_CALL_OUTPUT_ITEM_TYPES
        ):
            rewritten_item, item_changed = _compact_elide_inline_images(item)
            rewritten.append(rewritten_item)
            changed = changed or item_changed
        else:
            rewritten.append(item)
    return rewritten, changed


def _compact_elide_inline_images(value: JsonValue) -> tuple[JsonValue, bool]:
    """Replace inline image bytes with an explicit compact-only text marker."""

    if is_json_mapping(value):
        if value.get("type") == "input_image":
            image_url = value.get("image_url")
            if isinstance(image_url, str) and image_url.startswith("data:image/"):
                return (
                    {
                        "type": "input_text",
                        "text": f"{_COMPACT_OMITTED_INLINE_IMAGE_TEXT} ({len(image_url)} encoded characters).",
                    },
                    True,
                )
        if value.get("type") == "image_url":
            image_url = value.get("image_url")
            url = image_url.get("url") if is_json_mapping(image_url) else image_url
            if isinstance(url, str) and url.startswith("data:image/"):
                return (
                    {
                        "type": "text",
                        "text": f"{_COMPACT_OMITTED_INLINE_IMAGE_TEXT} ({len(url)} encoded characters).",
                    },
                    True,
                )
        rewritten_mapping: JsonObject = {}
        changed = False
        for key, item in value.items():
            rewritten_item, item_changed = _compact_elide_inline_images(item)
            rewritten_mapping[key] = rewritten_item
            changed = changed or item_changed
        return rewritten_mapping, changed
    if is_json_list(value):
        rewritten: list[JsonValue] = []
        changed = False
        for item in value:
            rewritten_item, item_changed = _compact_elide_inline_images(item)
            rewritten.append(rewritten_item)
            changed = changed or item_changed
        return rewritten, changed
    if isinstance(value, str) and "data:image/" in value:
        rewritten_value, replacements = _COMPACT_INLINE_IMAGE_DATA_URL_RE.subn(
            lambda match: f"{_COMPACT_OMITTED_INLINE_IMAGE_TEXT} ({len(match.group(0))} encoded characters).",
            value,
        )
        if replacements:
            return rewritten_value, True
    return value, False


def hosted_computer_screenshot_count(items: Iterable[JsonValue]) -> int:
    """Count hosted ``computer_call_output`` screenshots that carry inline image bytes.

    Neither compact preparation nor ``response.create`` slimming can replace one: a
    ``computer_screenshot`` output has no schema-valid text placeholder yet (#1950).
    """

    count = 0
    for item in items:
        if not is_json_mapping(item) or item.get("type") != "computer_call_output":
            continue
        output = item.get("output")
        if not is_json_mapping(output) or output.get("type") != "computer_screenshot":
            continue
        image_url = output.get("image_url")
        if isinstance(image_url, str) and image_url.startswith("data:image/"):
            count += 1
    return count


def hosted_computer_screenshot_note(count: int, *, slimmer: str) -> str:
    """Name the hosted screenshots a size error cannot slim, so the caller knows what to remove."""

    if count == 1:
        return (
            "The input holds a hosted computer screenshot (computer_call_output with a computer_screenshot output) "
            f"that {slimmer} cannot slim; remove the screenshot or start a new thread."
        )
    return (
        f"The input holds {count} hosted computer screenshots (computer_call_output with a computer_screenshot "
        f"output) that {slimmer} cannot slim; remove the screenshots or start a new thread."
    )


def _compact_fit_selected_indices_to_wire_budget(
    input_value: list[JsonValue],
    token_counts: list[int],
    *,
    selected_indices: set[int],
    required_indices: set[int],
    priority_indices: set[int] | None = None,
) -> set[int]:
    """Drop best-effort middle context until the exact serialized input fits."""

    selected = set(selected_indices)
    prioritized = priority_indices or set()

    def optional_drop_key(index: int) -> tuple[int, int, int]:
        if index in prioritized:
            return (0, 0, -index)
        return (1, min(index, len(input_value) - 1 - index), index)

    optional_indices = sorted(
        selected - required_indices,
        key=optional_drop_key,
        reverse=True,
    )
    marker_budget = max(
        0,
        _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS
        - _estimated_json_array_item_tokens(_compact_trim_marker(omitted_items=0, omitted_tokens=0)),
    )
    for index in optional_indices:
        candidate_input = _compact_trimmed_input_with_markers(input_value, token_counts, selected)
        if _estimated_json_tokens(candidate_input) <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS:
            break
        if index not in selected:
            continue
        trial = set(selected)
        trial.remove(index)
        trial = _compact_reconciled_tool_call_indices(
            input_value,
            trial,
            token_counts=token_counts,
            token_budget=marker_budget,
            required_indices=required_indices,
            allow_pair_additions=False,
        )
        if required_indices <= trial and trial != selected:
            selected = trial
    return selected


def validate_compact_input_wire_budget(payload: Mapping[str, JsonValue]) -> None:
    """Reject compact input that exceeds the upstream budget after transformations."""

    input_value = payload.get("input")
    if not is_json_list(input_value):
        return
    if _estimated_json_tokens(input_value) <= _MAX_COMPACT_UPSTREAM_ESTIMATED_TOKENS:
        return
    raise ClientPayloadError(
        "Compact input exceeds the upstream size limit after preparing the final wire payload.",
        param="input",
        code="responses_compact_input_too_large",
        error_type="invalid_request_error",
    )


def _compact_state_anchor_indices(input_value: list[JsonValue]) -> set[int]:
    preserved_indices: set[int] = set()
    for index, item in enumerate(input_value):
        if not is_json_mapping(item):
            continue
        item_mapping = item
        if item_mapping.get("type") == "additional_tools":
            preserved_indices.add(index)
            developer_index = index + 1
            if developer_index < len(input_value):
                developer_item = input_value[developer_index]
                if is_json_mapping(developer_item) and developer_item.get("role") == "developer":
                    developer_type = developer_item.get("type")
                    if developer_type is None or developer_type == "message":
                        preserved_indices.add(developer_index)
        if _is_preserved_non_message_directive(item_mapping):
            preserved_indices.add(index)
        if _compact_item_is_state_anchor(item_mapping):
            preserved_indices.add(index)
    return preserved_indices


def _compact_side_effect_anchor_indices(input_value: list[JsonValue]) -> set[int]:
    preserved_indices: set[int] = set()
    for index, item in enumerate(input_value):
        if (
            is_json_mapping(item)
            and _compact_item_is_side_effect_anchor(item)
            and isinstance(item.get("call_id"), str)
            and item["call_id"]
        ):
            preserved_indices.add(index)
    return preserved_indices


def _compact_reconciled_tool_call_indices(
    input_value: list[JsonValue],
    selected_indices: set[int],
    *,
    token_counts: list[int],
    token_budget: int,
    required_indices: set[int] | None = None,
    allow_pair_additions: bool = True,
) -> set[int]:
    call_indices_by_key: dict[tuple[str, str], list[int]] = {}
    output_indices_by_key: dict[tuple[str, str], list[int]] = {}
    for index, item in enumerate(input_value):
        if not is_json_mapping(item):
            continue
        call_id = item.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            continue
        item_type = item.get("type")
        if isinstance(item_type, str) and item_type in _COMPACT_TOOL_CALL_ITEM_TYPES:
            call_indices_by_key.setdefault((call_id, item_type), []).append(index)
        elif isinstance(item_type, str):
            matching_call_type = _COMPACT_TOOL_CALL_TYPE_BY_OUTPUT_TYPE.get(item_type)
            if matching_call_type is not None:
                output_indices_by_key.setdefault((call_id, matching_call_type), []).append(index)

    reconciled = set(selected_indices)
    protected_indices = required_indices or set()
    selected_tokens = sum(token_counts[index] for index in reconciled)

    def add_indices(indices: Iterable[int]) -> bool:
        nonlocal selected_tokens
        missing_indices = [index for index in indices if index not in reconciled]
        missing_tokens = sum(token_counts[index] for index in missing_indices)
        if selected_tokens + missing_tokens > token_budget:
            return False
        reconciled.update(missing_indices)
        selected_tokens += missing_tokens
        return True

    def remove_indices(indices: Iterable[int]) -> None:
        nonlocal selected_tokens
        for index in indices:
            if index in reconciled and index not in protected_indices:
                reconciled.remove(index)
                selected_tokens -= token_counts[index]

    def matching_call_index(call_indices: list[int], output_indices: list[int], output_index: int) -> int | None:
        unmatched_calls: list[int] = []
        call_index_set = set(call_indices)
        output_index_set = set(output_indices)
        for index in range(output_index):
            if index in call_index_set:
                unmatched_calls.append(index)
            elif index in output_index_set and unmatched_calls:
                unmatched_calls.pop()
        return unmatched_calls[-1] if unmatched_calls else None

    def matching_output_indices(call_indices: list[int], call_index: int, output_indices: list[int]) -> list[int]:
        next_call_indices = [next_call_index for next_call_index in call_indices if next_call_index > call_index]
        next_call_index = next_call_indices[0] if next_call_indices else None
        return [
            output_index
            for output_index in output_indices
            if output_index > call_index and (next_call_index is None or output_index < next_call_index)
        ][:1]

    for pair_key, output_indices in output_indices_by_key.items():
        selected_outputs = [index for index in output_indices if index in reconciled]
        if not selected_outputs:
            continue
        call_indices = call_indices_by_key.get(pair_key, [])
        for output_index in selected_outputs:
            call_index = matching_call_index(call_indices, output_indices, output_index)
            if call_index is None:
                remove_indices([output_index])
            elif not allow_pair_additions and call_index not in reconciled:
                remove_indices([output_index])
            elif not add_indices([call_index]):
                remove_indices([output_index])
    for pair_key, call_indices in call_indices_by_key.items():
        output_indices = output_indices_by_key.get(pair_key, [])
        for call_index in call_indices:
            if call_index not in reconciled:
                continue
            matched_output_indices = matching_output_indices(call_indices, call_index, output_indices)
            if not matched_output_indices:
                remove_indices([call_index])
                continue
            if not allow_pair_additions and any(index not in reconciled for index in matched_output_indices):
                remove_indices([call_index, *matched_output_indices])
                continue
            if not add_indices(matched_output_indices):
                remove_indices([call_index, *matched_output_indices])
    return reconciled


def _compact_item_is_state_anchor(item: Mapping[str, JsonValue]) -> bool:
    item_type = item.get("type")
    if item_type == "additional_tools":
        return True
    if item_type in {None, "message"} and item.get("role") in {"system", "developer"}:
        return True
    if item_type == "function_call":
        name = item.get("name")
        if isinstance(name, str) and name in _COMPACT_STATE_TOOL_NAMES:
            return True
        function = item.get("function")
        if is_json_mapping(function):
            function_name = function.get("name")
            if isinstance(function_name, str) and function_name in _COMPACT_STATE_TOOL_NAMES:
                return True
    for text in _compact_item_texts(item):
        stripped = text.lstrip()
        if stripped.startswith(_GOAL_CONTINUATION_CONTEXT_PREFIX):
            return True
        if stripped.startswith(_PLAN_MODE_CONTEXT_PREFIX):
            return True
    return False


def _compact_item_is_side_effect_anchor(item: Mapping[str, JsonValue]) -> bool:
    return is_downstream_side_effect_tool_call_item(item)


def _compact_item_texts(item: Mapping[str, JsonValue]) -> list[str]:
    content = item.get("content")
    if isinstance(content, str):
        return [content]
    if is_json_mapping(content):
        content_parts: list[JsonValue] = [content]
    elif is_json_list(content):
        content_parts = content
    else:
        return []

    texts: list[str] = []
    for part in content_parts:
        if isinstance(part, str):
            texts.append(part)
            continue
        if not is_json_mapping(part):
            continue
        text = part.get("text")
        if isinstance(text, str):
            texts.append(text)
    return texts


def responses_input_contains_goal_continuation_context(input_value: JsonValue) -> bool:
    """Return whether Responses input carries Codex's goal-continuation marker."""

    if not is_json_list(input_value):
        return False
    for item in input_value:
        if not is_json_mapping(item):
            continue
        for text in _compact_item_texts(item):
            if text.lstrip().startswith(_GOAL_CONTINUATION_CONTEXT_PREFIX):
                return True
    return False


def responses_request_contains_goal_continuation_context(payload: ResponsesRequest) -> bool:
    """Return whether a normalized request carries Codex's goal restart marker."""

    # ResponsesRequest normalization lifts developer/system input messages into
    # ``instructions``. The marker can therefore disappear from ``input`` and
    # follow pre-existing instruction text by the time affinity is classified.
    # Keep both locations in this check or a harmless parser refactor can
    # silently break restart recovery while marker-preservation tests still pass.
    instructions = payload.instructions
    if isinstance(instructions, str) and any(
        line.lstrip().startswith(_GOAL_CONTINUATION_CONTEXT_PREFIX) for line in instructions.splitlines()
    ):
        return True
    return responses_input_contains_goal_continuation_context(payload.input)


def _compact_trimmed_input_with_markers(
    input_value: list[JsonValue], token_counts: list[int], selected_indices: set[int]
) -> list[JsonValue]:
    trimmed: list[JsonValue] = []
    omitted_items = 0
    omitted_tokens = 0
    for index, item in enumerate(input_value):
        if index in selected_indices:
            if omitted_items:
                trimmed.append(_compact_trim_marker(omitted_items=omitted_items, omitted_tokens=omitted_tokens))
                omitted_items = 0
                omitted_tokens = 0
            trimmed.append(item)
        else:
            omitted_items += 1
            omitted_tokens += token_counts[index]
    if omitted_items:
        trimmed.append(_compact_trim_marker(omitted_items=omitted_items, omitted_tokens=omitted_tokens))
    return trimmed


def _compact_trim_prefix_count(token_counts: list[int]) -> int:
    used = 0
    count = 0
    for token_count in token_counts:
        if used + token_count > _COMPACT_UPSTREAM_HEAD_ESTIMATED_TOKENS:
            break
        used += token_count
        count += 1
    return count


def _compact_trim_suffix_indices(
    token_counts: list[int], *, selected_indices: set[int], start_index: int, token_budget: int
) -> set[int]:
    used = 0
    indices: set[int] = set()
    for index in range(len(token_counts) - 1, start_index - 1, -1):
        if index in selected_indices:
            continue
        token_count = token_counts[index]
        if indices and used + token_count > token_budget:
            break
        if not indices and token_count > token_budget:
            indices.add(index)
            break
        used += token_count
        indices.add(index)
    return indices


def _compact_trim_marker(*, omitted_items: int, omitted_tokens: int) -> JsonObject:
    return {
        "type": "message",
        "role": "user",
        "content": [
            {
                "type": "input_text",
                "text": (
                    "[compact trim] Omitted "
                    f"{omitted_items} input items (~{omitted_tokens} estimated tokens) "
                    "before forwarding this oversized compact request upstream. Required compact "
                    "state anchors and retained input items remain in their original order; "
                    "omitted items may include terminal context."
                ),
            }
        ],
    }


def _estimated_json_tokens(value: JsonValue) -> int:
    # Match stdlib/aiohttp's default JSON wire escaping and separators. Calling
    # this on the whole input list also counts brackets, commas, and inter-item
    # whitespace, so many individually small items cannot bypass the cap.
    serialized = json.dumps(value, ensure_ascii=True, sort_keys=True)
    return max(1, (len(serialized) + _ESTIMATED_CHARS_PER_TOKEN - 1) // _ESTIMATED_CHARS_PER_TOKEN)


def _estimated_json_array_item_tokens(value: JsonValue) -> int:
    serialized = json.dumps(value, ensure_ascii=True, sort_keys=True)
    # Every retained item also needs the array's comma-space delimiter. The
    # final whole-array validation below accounts exactly for brackets and the
    # missing delimiter after the last item.
    wire_chars = len(serialized) + 2
    return max(1, (wire_chars + _ESTIMATED_CHARS_PER_TOKEN - 1) // _ESTIMATED_CHARS_PER_TOKEN)


def _sanitize_interleaved_reasoning_input(payload: MutableJsonObject) -> None:
    input_value = payload.get("input")
    input_items = _json_list_or_none(input_value)
    if input_items is None:
        return
    payload["input"] = _sanitize_input_items(input_items)


def normalize_reasoning_aliases(payload: MutableJsonObject) -> None:
    reasoning_effort = payload.pop("reasoningEffort", None)
    snake_case_reasoning_effort = payload.pop("reasoning_effort", None)
    reasoning_summary = payload.pop("reasoningSummary", None)
    provider_thinking = payload.pop("thinking", None)
    provider_enable_thinking = payload.pop("enable_thinking", None)

    reasoning_payload = _json_mapping_or_none(payload.get("reasoning"))
    if reasoning_payload is not None:
        reasoning_map: MutableJsonObject = dict(reasoning_payload.items())
    else:
        reasoning_map = {}

    existing_effort = reasoning_map.get("effort")
    if existing_effort is None or (isinstance(existing_effort, str) and not existing_effort.strip()):
        reasoning_map.pop("effort", None)

    alias_effort = next(
        (
            candidate.strip()
            for candidate in (reasoning_effort, snake_case_reasoning_effort)
            if isinstance(candidate, str) and candidate.strip()
        ),
        None,
    )
    if alias_effort is not None and "effort" not in reasoning_map:
        reasoning_map["effort"] = alias_effort
    if isinstance(reasoning_summary, str) and "summary" not in reasoning_map:
        reasoning_map["summary"] = reasoning_summary

    provider_reasoning = _normalize_thinking_alias(
        provider_thinking,
        enable_thinking=provider_enable_thinking,
    )
    if provider_reasoning is not None:
        if "effort" not in reasoning_map and "effort" in provider_reasoning:
            reasoning_map["effort"] = provider_reasoning["effort"]
        if "summary" not in reasoning_map and "summary" in provider_reasoning:
            reasoning_map["summary"] = provider_reasoning["summary"]

    if reasoning_map:
        payload["reasoning"] = reasoning_map


def _normalize_thinking_alias(
    thinking: JsonValue,
    *,
    enable_thinking: JsonValue,
) -> MutableJsonObject | None:
    if isinstance(thinking, bool):
        if thinking:
            return {"effort": "medium"}
    if isinstance(thinking, str):
        normalized = thinking.strip().lower()
        if normalized in {"minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}:
            return {"effort": normalized}
        if normalized in {"enabled", "true", "on"}:
            return {"effort": "medium"}
    thinking_mapping = _json_mapping_or_none(thinking)
    if thinking_mapping is not None:
        normalized: MutableJsonObject = {}
        effort = thinking_mapping.get("effort")
        summary = thinking_mapping.get("summary")
        if isinstance(effort, str) and effort.strip():
            normalized["effort"] = effort.strip().lower()
        if isinstance(summary, str) and summary.strip():
            normalized["summary"] = summary.strip()
        thinking_type = thinking_mapping.get("type")
        if "effort" not in normalized and isinstance(thinking_type, str) and thinking_type.strip().lower() == "enabled":
            normalized["effort"] = "medium"
        enabled = thinking_mapping.get("enabled")
        if "effort" not in normalized and enabled is True:
            normalized["effort"] = "medium"
        if "effort" not in normalized and enable_thinking is True:
            normalized["effort"] = "medium"
        if normalized:
            return normalized

    # Disabled `thinking` spellings are inactive, not authoritative: a
    # separate enabled alias must still participate in policy evaluation.
    if isinstance(enable_thinking, bool):
        return {"effort": "medium"} if enable_thinking else None
    return None


def _normalize_openai_compatible_aliases(payload: MutableJsonObject) -> None:
    text_verbosity = payload.pop("textVerbosity", None)
    top_level_verbosity = payload.pop("verbosity", None)
    prompt_cache_key = payload.pop("promptCacheKey", None)
    prompt_cache_retention = payload.pop("promptCacheRetention", None)

    if isinstance(prompt_cache_key, str) and "prompt_cache_key" not in payload:
        payload["prompt_cache_key"] = prompt_cache_key
    if isinstance(prompt_cache_retention, str) and "prompt_cache_retention" not in payload:
        payload["prompt_cache_retention"] = prompt_cache_retention

    normalize_reasoning_aliases(payload)

    text_payload = _json_mapping_or_none(payload.get("text"))
    if text_payload is not None:
        text_map: MutableJsonObject = dict(text_payload.items())
    else:
        text_map = {}

    if isinstance(text_verbosity, str) and "verbosity" not in text_map:
        text_map["verbosity"] = text_verbosity
    if isinstance(top_level_verbosity, str) and "verbosity" not in text_map:
        text_map["verbosity"] = top_level_verbosity
    if text_map:
        payload["text"] = text_map


def _normalize_service_tier_aliases(payload: MutableJsonObject) -> None:
    service_tier = payload.get("service_tier")
    normalized = _normalize_service_tier_alias_value(service_tier)
    if isinstance(normalized, str):
        payload["service_tier"] = normalized


def _normalize_service_tier_alias_value(value: JsonValue) -> JsonValue:
    if not isinstance(value, str):
        return value
    if value.strip().lower() == "fast":
        return "priority"
    return value


def _normalize_input_text(text: str) -> list[JsonValue]:
    return [{"role": "user", "content": [{"type": "input_text", "text": text}]}]
