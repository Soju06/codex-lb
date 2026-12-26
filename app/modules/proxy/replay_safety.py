"""Fail-closed checks for moving a retained Responses request between accounts."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import deque
from collections.abc import Container, Mapping, Sequence
from dataclasses import dataclass
from math import isfinite
from typing import cast
from urllib.parse import urlsplit
from uuid import UUID

from app.core.openai.requests import extract_input_file_ids
from app.core.types import JsonValue
from app.core.utils.sse import parse_sse_data_json

_TOOL_CALL_TYPE_BY_OUTPUT_TYPE = {
    "function_call_output": "function_call",
    "custom_tool_call_output": "custom_tool_call",
    "apply_patch_call_output": "apply_patch_call",
    "tool_search_output": "tool_search_call",
}
_TOOL_CALL_TYPES = frozenset(_TOOL_CALL_TYPE_BY_OUTPUT_TYPE.values())
_ACCOUNT_NEUTRAL_REPLAY_OMITTED_ITEM_TYPES = frozenset({"reasoning", "web_search_call"})
_INTERNAL_CHAT_MESSAGE_METADATA_FIELD = "internal_chat_message_metadata_passthrough"
_ACCOUNT_NEUTRAL_INTERNAL_CHAT_MESSAGE_METADATA_FIELDS = frozenset({"turn_id"})
_HOST_AUTOMATION_HEARTBEAT_FIELDS = frozenset(
    {"internal_chat_message_metadata_passthrough", "name", "namespace", "output", "type"}
)
_HOST_AUTOMATION_HEARTBEAT_METADATA_FIELDS = frozenset({"create_time", "turn_id"})
_HOST_AUTOMATION_HEARTBEAT_OUTPUT_RE = re.compile(
    r"<heartbeat><automation_id>[^<>\s]+</automation_id>"
    r"(?:<current_time_iso>[^<>\s]+</current_time_iso>)?</heartbeat>"
)
_ACCOUNT_NEUTRAL_TOOL_TYPES = frozenset({"custom", "function", "web_search", "web_search_preview"})
_ACCOUNT_NEUTRAL_TOOL_DECLARATION_FIELDS = {
    "custom": frozenset({"description", "format", "name", "type"}),
    "function": frozenset({"description", "name", "parameters", "strict", "type"}),
    "web_search": frozenset({"filters", "search_context_size", "type", "user_location"}),
    "web_search_preview": frozenset({"filters", "search_context_size", "type", "user_location"}),
}
_ACCOUNT_NEUTRAL_TOOL_CHOICE_STRINGS = frozenset({"auto", "none", "required"})
_ACCOUNT_NEUTRAL_WEB_SEARCH_CONTEXT_SIZES = frozenset({"high", "low", "medium"})
_ACCOUNT_NEUTRAL_WEB_SEARCH_FILTER_FIELDS = frozenset({"allowed_domains"})
_ACCOUNT_NEUTRAL_WEB_SEARCH_LOCATION_FIELDS = frozenset({"city", "country", "region", "timezone", "type"})
_ACCOUNT_NEUTRAL_TOOL_SEARCH_LOADABLE_TOOL_TYPES = frozenset({"custom", "function"})
_ACCOUNT_NEUTRAL_TOOL_SEARCH_NAMESPACE_FIELDS = frozenset({"description", "name", "tools", "type"})
_ACCOUNT_NEUTRAL_MESSAGE_ROLES = frozenset({"assistant", "developer", "system", "user"})
_ACCOUNT_NEUTRAL_INPUT_ITEM_TYPES = frozenset(
    {
        "additional_tools",
        "apply_patch_call",
        "apply_patch_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "function_call",
        "function_call_output",
        "input_file",
        "input_image",
        "input_text",
        "message",
        "tool_search_call",
        "tool_search_output",
    }
)
_ACCOUNT_NEUTRAL_MESSAGE_CONTENT_TYPES = frozenset(
    {"input_file", "input_image", "input_text", "output_text", "refusal", "text"}
)
# The content parts a client may send as input items in their own right, rather
# than inside a message. Both readings mean the same thing -- this is the user's
# content -- and the relocation key relies on that.
_ACCOUNT_NEUTRAL_BARE_INPUT_PART_TYPES = frozenset({"input_file", "input_image", "input_text"})
_ACCOUNT_NEUTRAL_MESSAGE_FIELDS = frozenset(
    {"content", "id", _INTERNAL_CHAT_MESSAGE_METADATA_FIELD, "phase", "role", "status", "type"}
)
_ACCOUNT_NEUTRAL_CONTENT_FIELDS = {
    "input_file": frozenset({"file_data", "file_id", "file_url", "filename", "type"}),
    "input_image": frozenset({"detail", "file_id", "image_url", "type"}),
    "input_text": frozenset({"text", "type"}),
    "output_text": frozenset({"text", "type"}),
    "refusal": frozenset({"refusal", "type"}),
    "text": frozenset({"text", "type"}),
}
_ANNOTATIONS_FIELD = "annotations"
_ACCOUNT_NEUTRAL_INPUT_ITEM_FIELDS = {
    "additional_tools": frozenset({"role", "tools", "type"}),
    "configuration_update": frozenset({"reasoning", "type"}),
    "apply_patch_call": frozenset(
        {
            "call_id",
            "caller",
            "id",
            "input",
            _INTERNAL_CHAT_MESSAGE_METADATA_FIELD,
            "operation",
            "patch",
            "status",
            "type",
        }
    ),
    "apply_patch_call_output": frozenset(
        {"call_id", "caller", "id", _INTERNAL_CHAT_MESSAGE_METADATA_FIELD, "output", "status", "type"}
    ),
    "custom_tool_call": frozenset(
        {"call_id", "caller", "id", "input", _INTERNAL_CHAT_MESSAGE_METADATA_FIELD, "name", "status", "type"}
    ),
    "custom_tool_call_output": frozenset(
        {"call_id", "caller", "id", _INTERNAL_CHAT_MESSAGE_METADATA_FIELD, "output", "status", "type"}
    ),
    "function_call": frozenset(
        {"arguments", "call_id", "caller", "id", _INTERNAL_CHAT_MESSAGE_METADATA_FIELD, "name", "status", "type"}
    ),
    "function_call_output": frozenset(
        {"call_id", "caller", "id", _INTERNAL_CHAT_MESSAGE_METADATA_FIELD, "output", "status", "type"}
    ),
    "tool_search_call": frozenset(
        {"arguments", "call_id", "caller", "execution", "id", _INTERNAL_CHAT_MESSAGE_METADATA_FIELD, "status", "type"}
    ),
    "tool_search_output": frozenset(
        {"call_id", "caller", "execution", "id", _INTERNAL_CHAT_MESSAGE_METADATA_FIELD, "status", "tools", "type"}
    ),
}
_ACCOUNT_NEUTRAL_ITEM_STATUSES = frozenset({"completed", "failed"})
_ACCOUNT_NEUTRAL_APPLY_PATCH_OPERATION_FIELDS = {
    "create_file": frozenset({"diff", "path", "type"}),
    "delete_file": frozenset({"path", "type"}),
    "update_file": frozenset({"diff", "path", "type"}),
}
_ACCOUNT_NEUTRAL_REASONING_CONFIG_FIELDS = frozenset({"effort", "summary", "context"})
_ACCOUNT_NEUTRAL_CLIENT_METADATA_FIELDS = frozenset(
    {
        "session_id",
        "thread_id",
        "turn_id",
        "parent_turn_id",
        "root_turn_id",
        "ws_request_header_x_openai_internal_codex_responses_lite",
        "x-codex-installation-id",
        "x-codex-parent-thread-id",
        "x-codex-turn-metadata",
        "x-codex-window-id",
        "x-openai-subagent",
    }
)
_ACCOUNT_SCOPED_HOSTED_INPUT_TYPES = frozenset(
    {
        "code_interpreter_call",
        "computer_call",
        "computer_call_output",
        "file_search_call",
        "image_generation_call",
        "item_reference",
    }
)
# A rebuilt conversation is dispatched whole to a replacement account, so both
# what the rebuild reads and what it costs to assemble have to stop somewhere.
# These are transport invariants rather than operator knobs, and the Settings
# ratchet is full.
RELOCATION_TRANSCRIPT_MAX_TURNS = 128
RELOCATION_TRANSCRIPT_MAX_BYTES = 8 * 1024 * 1024
# Turns and bytes bound neither of the things every per-item cost here scales
# with: the smallest legal item repeated until the byte budget is spent is six
# figures of them inside a chain of one turn. Wide enough for a 128-turn thread
# whose every stored request restated the whole conversation, which is what the
# turn cap and a full-resend client produce together.
RELOCATION_TRANSCRIPT_MAX_ITEMS = 32768
# Compares equal to nothing, itself included, because identity is the only thing
# ever asked of it. A sentinel that is merely an unlikely key is an argument
# about what keys look like, and the prefix function below is wrong rather than
# imprecise if that argument ever stops holding.
_OVERLAP_SENTINEL = object()
_RELOCATION_TEXT_PART_TYPES = frozenset({"input_text", "output_text", "text"})

_RESPONSE_CREATE_EVENT_TYPE = "response.create"
_ATTEMPT_START_EVENT_TYPE = "response.created"
_ANSWERED_TERMINAL_EVENT_TYPES = frozenset({"response.completed", "response.incomplete"})
_ABANDONED_TERMINAL_EVENT_TYPES = frozenset({"error", "response.failed"})
_RESPONSE_OUTPUT_ITEM_DONE_EVENT_TYPE = "response.output_item.done"
_RESPONSES_PAYLOAD_FIELDS_WITH_DEDICATED_VALIDATION = frozenset(
    {
        "conversation",
        "client_metadata",
        "include",
        "input",
        "instructions",
        "metadata",
        "model",
        "parallel_tool_calls",
        "previous_response_id",
        "prompt",
        "prompt_cache_key",
        "reasoning",
        "service_tier",
        "store",
        "stream",
        "text",
        "tool_choice",
        "tools",
        "truncation",
    }
)


@dataclass(frozen=True, slots=True)
class AccountNeutralReplayProjection:
    input_items: list[JsonValue]
    stored_prefix_count: int
    canonical_lite_developer_index: int | None = None
    """Projected index of the canonical Responses-Lite developer instruction.

    Set only when the original stored prefix begins with a valid
    ``additional_tools`` bundle and the developer message is that bundle's
    original immediate successor. ``None`` keeps every stored developer
    position fail-closed, so projection can never make a non-adjacent
    developer message look canonical.
    """

    omitted_tool_after_followup: bool = False
    omitted_tool_in_suffix: bool = False
    omitted_tool_after_retained_output: bool = False
    hoisted_instruction_in_suffix: bool = False


def is_codex_all_turns_context_payload(payload: object) -> bool:
    """Return whether a request payload declares ``reasoning.context == 'all_turns'``."""

    reasoning: object
    if isinstance(payload, Mapping):
        reasoning = payload.get("reasoning")
    else:
        reasoning = getattr(payload, "reasoning", None)
    if isinstance(reasoning, Mapping):
        return reasoning.get("context") == "all_turns"
    return getattr(reasoning, "context", None) == "all_turns"


def project_responses_input_for_account_neutral_fresh_replay(
    input_items: list[JsonValue],
    *,
    stored_count: int,
    preserve_developer_message_ids: bool = False,
    strip_encrypted_client_tool_calls: bool = False,
    hoisted_instruction_positions: Sequence[int] = (),
    codex_context_all_turns: bool = False,
) -> AccountNeutralReplayProjection | None:
    """Remove known response-owned bookkeeping after durable prefix proof.

    ``preserve_developer_message_ids`` is classification-only evidence for
    inline Responses-Lite messages. A projection created with that option must
    not be serialized as an account-neutral replay payload.
    ``strip_encrypted_client_tool_calls`` is for the verified HTTP bridge resend.
    Its caller still has to validate the projected history and output pairs.
    """

    if stored_count <= 0 or stored_count > len(input_items):
        return None

    projected_items: list[JsonValue] = []
    projected_stored_count = 0
    canonical_lite_developer_index: int | None = None
    fresh_followup_seen = False
    omitted_tool_after_followup = False
    omitted_tool_in_suffix = False
    omitted_tool_after_retained_output = False
    raw_canonical_lite_developer_index = _canonical_lite_developer_index(
        input_items,
        stored_count=stored_count,
        codex_context_all_turns=codex_context_all_turns,
    )
    for index, item in enumerate(input_items):
        projected_item = _project_account_neutral_replay_item(
            item,
            preserve_developer_message_ids=preserve_developer_message_ids,
            strip_encrypted_client_tool_calls=strip_encrypted_client_tool_calls,
            codex_context_all_turns=codex_context_all_turns,
        )
        if index >= stored_count and isinstance(item, dict):
            if projected_item is None and item.get("type") != "reasoning":
                omitted_tool_in_suffix = True
                omitted_tool_after_retained_output = True
                if fresh_followup_seen:
                    omitted_tool_after_followup = True
            elif isinstance(projected_item, dict):
                if _is_retained_response_message(projected_item):
                    fresh_followup_seen = False
                    omitted_tool_after_followup = False
                    omitted_tool_after_retained_output = False
                elif _is_fresh_followup_input(projected_item):
                    fresh_followup_seen = True
        if projected_item is not None:
            projected_items.append(projected_item)
            # The canonical position is the bundle's original immediate
            # successor. Anchoring on the original index keeps a projected-out
            # item between the bundle and a later developer message from
            # collapsing into the same slot.
            if index == raw_canonical_lite_developer_index and len(projected_items) == 2:
                canonical_lite_developer_index = 1
        if index + 1 == stored_count:
            projected_stored_count = len(projected_items)

    return AccountNeutralReplayProjection(
        input_items=projected_items,
        stored_prefix_count=projected_stored_count,
        canonical_lite_developer_index=canonical_lite_developer_index,
        omitted_tool_after_followup=omitted_tool_after_followup,
        omitted_tool_in_suffix=omitted_tool_in_suffix,
        omitted_tool_after_retained_output=omitted_tool_after_retained_output,
        hoisted_instruction_in_suffix=any(pos >= stored_count for pos in hoisted_instruction_positions),
    )


def _canonical_lite_developer_index(
    input_items: list[JsonValue],
    *,
    stored_count: int,
    codex_context_all_turns: bool = False,
) -> int | None:
    """Return the raw index of the canonical Responses-Lite developer message.

    The canonical shape is an ``additional_tools`` bundle at index 0 whose
    immediate successor is an inline developer message, both inside the stored
    prefix. Raw-item readers must use this rather than a projected index,
    because projection may drop items and shift positions.
    """

    if (
        stored_count >= 2
        and _is_canonical_lite_tool_bundle(
            input_items[0],
            codex_context_all_turns=codex_context_all_turns,
        )
        and _is_inline_developer_message(input_items[1])
    ):
        return 1
    return None


def _is_canonical_lite_tool_bundle(
    item: JsonValue,
    *,
    codex_context_all_turns: bool = False,
) -> bool:
    if not isinstance(item, dict) or item.get("type") != "additional_tools" or item.get("role") != "developer":
        return False
    checked_item: Mapping[str, JsonValue] = item
    if codex_context_all_turns and "id" in item:
        if not _is_codex_local_item_id(item.get("id"), "at_"):
            return False
        checked_item = {key: value for key, value in item.items() if key != "id"}
    return _input_item_has_only_known_fields(checked_item, "additional_tools") and _tools_are_account_neutral(
        item.get("tools")
    )


def _is_inline_developer_message(item: JsonValue) -> bool:
    return isinstance(item, dict) and item.get("role") == "developer" and item.get("type") != "additional_tools"


def _project_account_neutral_replay_item(
    item: JsonValue,
    *,
    preserve_developer_message_ids: bool,
    strip_encrypted_client_tool_calls: bool = False,
    codex_context_all_turns: bool = False,
) -> JsonValue | None:
    if not isinstance(item, dict):
        return item

    item_type = item.get("type")
    if preserve_developer_message_ids and item.get("role") == "developer" and item_type != "additional_tools":
        if codex_context_all_turns and _is_codex_local_item_id(item.get("id"), "msg_"):
            projected_item = dict(item)
            projected_item.pop("id", None)
            return projected_item
        # Classification must see every inline developer-role item before
        # projection can omit response-owned bookkeeping types. The
        # additional_tools bundle is a distinct Responses-Lite input item,
        # not an inline developer message.
        return item
    if item_type is not None and not isinstance(item_type, str):
        return item
    if item_type == "agent_message":
        # Only same-owner context proofs accept these opaque input items.
        # Preserve their complete shape for validation; they are not portable.
        return item
    if item_type == "reasoning" or (
        item_type in _ACCOUNT_NEUTRAL_REPLAY_OMITTED_ITEM_TYPES and item.get("status") == "completed"
    ):
        return None

    omit_encrypted_call_copy = (
        strip_encrypted_client_tool_calls
        and item_type in ("function_call", "custom_tool_call")
        and item.get("status") == "completed"
        and _is_nonblank_string(item.get("encrypted_content"))
        and _is_nonblank_string(item.get("call_id"))
        and _is_nonblank_string(item.get("arguments" if item_type == "function_call" else "input"))
        and _caller_is_self_contained(item)
        and _tool_call_is_self_contained(item_type, item)
    )
    if "id" not in item and not omit_encrypted_call_copy:
        return item
    projected_item = dict(item)
    projected_item.pop("id", None)
    if omit_encrypted_call_copy:
        projected_item.pop("encrypted_content")
    return projected_item


def responses_input_items_are_self_contained_fresh_replay(input_items: list[JsonValue]) -> bool:
    unsettled_call_ids_by_type: dict[str, set[str]] = {item_type: set() for item_type in _TOOL_CALL_TYPES}
    seen_call_ids: set[str] = set()
    settled_call_ids: set[str] = set()
    pending_tool_search_call_ids: deque[str] = deque()
    for item in input_items:
        if not isinstance(item, dict):
            return False
        if _is_host_automation_heartbeat_input(item):
            if any(unsettled_call_ids_by_type.values()):
                return False
            continue
        if "type" in item and not _is_nonblank_string(item.get("type")):
            return False
        if item.get("id") not in (None, ""):
            return False
        if not _internal_chat_message_metadata_is_account_neutral(item.get(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD)):
            return False
        item_type_value = item.get("type")
        item_type = item_type_value if isinstance(item_type_value, str) else None
        if not _input_item_has_only_known_fields(item, item_type):
            return False
        call_id_value = item.get("call_id")
        call_id = cast(str, call_id_value) if _is_nonblank_string(call_id_value) else None
        if item_type in {"tool_search_call", "tool_search_output"} and not _is_nonblank_string(call_id_value):
            return False
        if item_type in {"tool_search_call", "tool_search_output"} and "status" in item and item["status"] is None:
            return False
        if item_type in _TOOL_CALL_TYPES:
            if (
                call_id is None
                or call_id in seen_call_ids
                or not _caller_is_self_contained(item)
                or not _tool_call_is_self_contained(item_type, item)
            ):
                return False
            seen_call_ids.add(call_id)
            unsettled_call_ids_by_type[item_type].add(call_id)
            if item_type == "tool_search_call":
                pending_tool_search_call_ids.append(call_id)
            continue
        call_item_type = _TOOL_CALL_TYPE_BY_OUTPUT_TYPE.get(item_type or "")
        if call_item_type is not None:
            if (
                call_id is None
                or call_id not in unsettled_call_ids_by_type[call_item_type]
                or call_id in settled_call_ids
                or not _caller_is_self_contained(item)
                or not _tool_output_is_self_contained(item_type or "", item)
            ):
                return False
            if call_item_type == "tool_search_call":
                if not pending_tool_search_call_ids or pending_tool_search_call_ids.popleft() != call_id:
                    return False
            unsettled_call_ids_by_type[call_item_type].remove(call_id)
            settled_call_ids.add(call_id)
    return all(not call_ids for call_ids in unsettled_call_ids_by_type.values())


def _internal_chat_message_metadata_is_account_neutral(value: JsonValue | None) -> bool:
    if value is None:
        return True
    return (
        isinstance(value, dict)
        and set(value) == _ACCOUNT_NEUTRAL_INTERNAL_CHAT_MESSAGE_METADATA_FIELDS
        and _is_nonblank_string(value.get("turn_id"))
    )


def responses_input_suffix_retains_prior_output(
    input_items: list[JsonValue],
    *,
    stored_count: int,
    canonical_lite_developer_index: int | None = None,
    allow_same_owner_agent_messages: bool = False,
    codex_context_all_turns: bool = False,
) -> bool:
    """Prove that a stored input prefix is followed by prior output and new input."""

    if stored_count <= 0 or len(input_items) <= stored_count:
        return False
    prefix_state = _direct_tool_call_prefix_state(
        input_items[:stored_count],
        canonical_lite_developer_index=canonical_lite_developer_index,
        codex_context_all_turns=codex_context_all_turns,
    )
    if prefix_state is None:
        return False
    pending_suffix_calls, seen_suffix_call_ids = prefix_state
    retained_output_seen = False
    retained_output_is_final_answer = False
    fresh_followup_seen = False
    fresh_followup_count = 0
    fresh_followup_is_user_message = False
    fresh_developer_followup_seen = False
    for item in input_items[stored_count:]:
        if fresh_developer_followup_seen or not isinstance(item, dict):
            return False
        item_type_value = item.get("type")
        if "type" in item and not _is_nonblank_string(item_type_value):
            return False
        item_type = item_type_value if isinstance(item_type_value, str) else None
        if _is_host_automation_heartbeat_input(item):
            if not retained_output_seen or pending_suffix_calls:
                return False
            fresh_followup_seen = True
            fresh_followup_count += 1
            fresh_followup_is_user_message = False
            continue
        if item_type in _TOOL_CALL_TYPES:
            if item.get("status") not in (None, "completed"):
                return False
            call_id = item.get("call_id")
            if not isinstance(call_id, str) or not call_id or call_id in seen_suffix_call_ids:
                return False
            seen_suffix_call_ids.add(call_id)
            pending_suffix_calls.append((item_type, call_id))
            # Without a persisted output manifest, a call/output pair cannot
            # prove that an omitted parallel call was not part of the response.
            # Require a later completed assistant message as the turn boundary.
            retained_output_seen = False
            retained_output_is_final_answer = False
            fresh_followup_seen = False
            fresh_followup_count = 0
            fresh_followup_is_user_message = False
            continue
        call_type = _TOOL_CALL_TYPE_BY_OUTPUT_TYPE.get(item_type or "")
        if call_type is not None:
            if item.get("status") not in (None, "completed", "failed"):
                return False
            call_id = item.get("call_id")
            if not isinstance(call_id, str) or not pending_suffix_calls:
                return False
            if pending_suffix_calls[0] != (call_type, call_id):
                return False
            pending_suffix_calls.popleft()
            continue
        if item_type in (None, "message") and item.get("role") == "assistant":
            if pending_suffix_calls or not _is_retained_response_message(item):
                return False
            retained_output_seen = True
            retained_output_is_final_answer = item.get("phase") == "final_answer"
            fresh_followup_seen = False
            fresh_followup_count = 0
            fresh_followup_is_user_message = False
            continue
        if _is_fresh_followup_input(item) or (allow_same_owner_agent_messages and _is_same_owner_agent_message(item)):
            if not retained_output_seen or pending_suffix_calls:
                return False
            fresh_followup_seen = True
            fresh_followup_count += 1
            fresh_followup_is_user_message = item_type in (None, "message") and item.get("role") == "user"
            continue
        if codex_context_all_turns and item_type == "configuration_update":
            if pending_suffix_calls or not _configuration_update_is_account_neutral(item):
                return False
            continue
        if codex_context_all_turns and item.get("role") == "developer" and item_type != "additional_tools":
            if pending_suffix_calls or not _codex_developer_message_is_transparent(item, item_type=item_type):
                return False
            continue
        if _fresh_developer_message_is_transparent(item):
            if (
                not fresh_followup_seen
                or fresh_followup_count != 1
                or not fresh_followup_is_user_message
                or not retained_output_is_final_answer
                or pending_suffix_calls
            ):
                return False
            fresh_developer_followup_seen = True
            continue
        return False
    return retained_output_seen and fresh_followup_seen and not pending_suffix_calls


def durable_tool_call_identity(item: Mapping[str, JsonValue]) -> str | None:
    item_type = item.get("type")
    if not isinstance(item_type, str) or item_type not in _TOOL_CALL_TYPES:
        return None
    if not _tool_call_is_self_contained(item_type, item):
        return None
    fields: dict[str, JsonValue] = {"type": item_type}
    for key in ("name", "arguments", "input", "operation", "patch"):
        if key in item:
            fields[key] = item[key]
    encoded = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return f"v1:{item_type}:{hashlib.sha256(encoded.encode()).hexdigest()}"


def _manifest_call_type(value: str) -> str:
    parts = value.split(":")
    return parts[1] if len(parts) == 3 and parts[0] == "v1" else value


def _manifest_identity_matches(expected: str, actual: str | None) -> bool:
    if actual is None:
        return False
    if actual == expected:
        return True
    parts = expected.split(":")
    if len(parts) != 3 or parts[0] != "v1":
        return False
    item_type, digest_field = parts[1], parts[2]
    if "|" not in digest_field:
        return False
    return any(f"v1:{item_type}:{candidate}" == actual for candidate in digest_field.split("|") if candidate)


def _pending_prefix_matches_manifest(
    prefix: list[JsonValue],
    pending: Mapping[str, str],
    manifest: Mapping[str, str],
    *,
    allow_legacy_types: bool = False,
) -> bool:
    if pending.keys() != manifest.keys():
        return False
    for item in prefix:
        if (
            not isinstance(item, dict)
            or not isinstance(item_type := item.get("type"), str)
            or item_type not in _TOOL_CALL_TYPES
        ):
            continue
        call_id = item.get("call_id")
        if not isinstance(call_id, str) or call_id not in pending:
            continue
        expected = manifest[call_id]
        if allow_legacy_types and expected == pending[call_id]:
            continue
        if not _manifest_identity_matches(expected, durable_tool_call_identity(item)) or not _caller_is_self_contained(
            item
        ):
            return False
    return True


def project_responses_input_retaining_prior_output(
    input_items: list[JsonValue],
) -> AccountNeutralReplayProjection | None:
    """Project a full resend whose final assistant turn precedes fresh input."""

    last_assistant_index: int | None = None
    for index in range(len(input_items) - 1, -1, -1):
        item = input_items[index]
        if isinstance(item, dict) and item.get("type") in (None, "message") and item.get("role") == "assistant":
            last_assistant_index = index
            break
    if last_assistant_index is None or last_assistant_index == 0:
        return None
    projection = project_responses_input_for_account_neutral_fresh_replay(
        input_items,
        stored_count=last_assistant_index,
    )
    if projection is None or not responses_input_suffix_retains_prior_output(
        projection.input_items,
        stored_count=projection.stored_prefix_count,
        canonical_lite_developer_index=projection.canonical_lite_developer_index,
    ):
        return None
    return projection


def responses_input_suffix_matches_pending_tool_calls(
    input_items: list[JsonValue],
    *,
    stored_count: int,
    pending_tool_calls: Mapping[str, str],
    canonical_lite_developer_index: int | None = None,
    hoisted_instruction_positions: Sequence[int] = (),
    allow_same_owner_agent_messages: bool = False,
    codex_context_all_turns: bool = False,
) -> bool:
    """Prove the suffix exactly settles the durable prior-response call manifest."""

    if stored_count <= 0 or len(input_items) <= stored_count or not pending_tool_calls:
        return False
    if any(pos >= stored_count for pos in hoisted_instruction_positions):
        return False
    prefix_state = _direct_tool_call_prefix_state(
        input_items[:stored_count],
        allow_historical_developer_interleave=True,
        canonical_lite_developer_index=canonical_lite_developer_index,
        codex_context_all_turns=codex_context_all_turns,
    )
    if prefix_state is None:
        return False
    prefix_pending_calls, prefix_seen_call_ids = prefix_state
    expected = {call_id: _manifest_call_type(value) for call_id, value in pending_tool_calls.items()}
    prefix_pending = {call_id: call_type for call_type, call_id in prefix_pending_calls}
    if prefix_pending:
        if not _pending_prefix_matches_manifest(input_items[:stored_count], prefix_pending, pending_tool_calls):
            return False
    elif prefix_seen_call_ids & pending_tool_calls.keys():
        return False
    suffix = input_items[stored_count:]
    if allow_same_owner_agent_messages:
        # New subagent input may follow the settled response, but cannot stand
        # in for a missing call/output or interrupt a parallel call batch. Only
        # the proof view omits these items; dispatch retains the original body
        # on its proven owner. Account-neutral checks still reject them.
        while suffix and _is_same_owner_agent_message(suffix[-1]):
            suffix.pop()
    if (
        len(suffix) == 3
        and isinstance(suffix[1], dict)
        and _fresh_developer_message_is_transparent(suffix[1])
        and _fresh_developer_interleave_is_bounded(suffix, index=1)
    ):
        suffix = [suffix[0], suffix[2]]
    if codex_context_all_turns:
        while suffix and isinstance(suffix[-1], dict):
            tail_item = suffix[-1]
            tail_type_value = tail_item.get("type")
            tail_type = tail_type_value if isinstance(tail_type_value, str) else None
            if (tail_item.get("role") == "developer" and tail_type != "additional_tools") and (
                _codex_developer_message_is_transparent(tail_item, item_type=tail_type)
            ):
                suffix.pop()
                continue
            if tail_type == "configuration_update" and _configuration_update_is_account_neutral(tail_item):
                suffix.pop()
                continue
            break

    # A goal restart or steer can append user input after a fully settled
    # prior-response tool batch. Prove that batch independently: new input
    # must not stand in for a missing parallel call or interrupt its results.
    def _is_trailing_followup_item(item: Mapping[str, JsonValue]) -> bool:
        if _is_fresh_followup_input(item) or (allow_same_owner_agent_messages and _is_same_owner_agent_message(item)):
            return True
        if not codex_context_all_turns:
            return False
        item_type_value = item.get("type")
        item_type = item_type_value if isinstance(item_type_value, str) else None
        if item_type == "configuration_update":
            return _configuration_update_is_account_neutral(item)
        return (
            item.get("role") == "developer"
            and item_type != "additional_tools"
            and _codex_developer_message_is_transparent(item, item_type=item_type)
        )

    first_followup = next(
        (index for index, item in enumerate(suffix) if isinstance(item, dict) and _is_trailing_followup_item(item)),
        len(suffix),
    )
    if not all(isinstance(item, dict) and _is_trailing_followup_item(item) for item in suffix[first_followup:]):
        return False
    suffix = suffix[:first_followup]
    if not all(
        isinstance(item, dict)
        and isinstance(item.get("type"), str)
        and item.get("type") in (_TOOL_CALL_TYPES | _TOOL_CALL_TYPE_BY_OUTPUT_TYPE.keys())
        for item in suffix
    ):
        return False
    if any(_is_host_automation_heartbeat_input(item) for item in suffix if isinstance(item, dict)):
        return False
    if codex_context_all_turns:
        normalized_suffix: list[JsonValue] = []
        for item in suffix:
            normalized_item = _strip_codex_context_tool_fields(cast(Mapping[str, JsonValue], item))
            if normalized_item is None:
                return False
            normalized_suffix.append(normalized_item)
        suffix = normalized_suffix
    if not prefix_pending and not responses_input_items_are_self_contained_fresh_replay(suffix):
        return False
    suffix_calls: dict[str, str] = {}
    suffix_output_order: list[tuple[str, str]] = []
    suffix_outputs: dict[str, str] = {}
    for item in cast(list[dict[str, JsonValue]], suffix):
        item_type = cast(str, item["type"])
        call_id = item.get("call_id")
        if not _is_nonblank_string(call_id):
            return False
        call_id_str = cast(str, call_id)
        if item_type in _TOOL_CALL_TYPES:
            if call_id_str in suffix_calls:
                return False
            suffix_calls[call_id_str] = item_type
        else:
            if call_id_str in suffix_outputs:
                return False
            if "id" in item or set(item) - _ACCOUNT_NEUTRAL_INPUT_ITEM_FIELDS[item_type]:
                return False
            if (
                not _internal_chat_message_metadata_is_account_neutral(item.get(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD))
                or not _caller_is_self_contained(item)
                or not _tool_output_is_self_contained(item_type, item)
            ):
                return False
            output_call_type = _TOOL_CALL_TYPE_BY_OUTPUT_TYPE[item_type]
            suffix_outputs[call_id_str] = output_call_type
            suffix_output_order.append((output_call_type, call_id_str))
    if prefix_pending:
        return not suffix_calls and suffix_output_order == list(prefix_pending_calls)
    return suffix_calls == expected and suffix_outputs == expected


def responses_replay_projection_retains_required_context(
    replay_projection: AccountNeutralReplayProjection,
    *,
    pending_tool_calls: Mapping[str, str] | None = None,
    allow_same_owner_agent_messages: bool = False,
    codex_context_all_turns: bool = False,
) -> bool:
    """Prove a projected suffix retains prior output or settles the pending manifest."""

    if replay_projection.omitted_tool_after_followup or replay_projection.omitted_tool_after_retained_output:
        return False
    if pending_tool_calls:
        if (
            not replay_projection.hoisted_instruction_in_suffix
            and not replay_projection.omitted_tool_in_suffix
            and responses_input_suffix_matches_pending_tool_calls(
                replay_projection.input_items,
                stored_count=replay_projection.stored_prefix_count,
                pending_tool_calls=pending_tool_calls,
                canonical_lite_developer_index=replay_projection.canonical_lite_developer_index,
                allow_same_owner_agent_messages=allow_same_owner_agent_messages,
                codex_context_all_turns=codex_context_all_turns,
            )
        ):
            return True
        return responses_input_suffix_retains_prior_output(
            replay_projection.input_items,
            stored_count=replay_projection.stored_prefix_count,
            canonical_lite_developer_index=replay_projection.canonical_lite_developer_index,
            allow_same_owner_agent_messages=allow_same_owner_agent_messages,
            codex_context_all_turns=codex_context_all_turns,
        ) and _suffix_settles_pending_tool_manifest(
            replay_projection.input_items,
            stored_count=replay_projection.stored_prefix_count,
            pending_tool_calls=pending_tool_calls,
            canonical_lite_developer_index=replay_projection.canonical_lite_developer_index,
            codex_context_all_turns=codex_context_all_turns,
        )
    return responses_input_suffix_retains_prior_output(
        replay_projection.input_items,
        stored_count=replay_projection.stored_prefix_count,
        canonical_lite_developer_index=replay_projection.canonical_lite_developer_index,
        allow_same_owner_agent_messages=allow_same_owner_agent_messages,
        codex_context_all_turns=codex_context_all_turns,
    )


def _suffix_settles_pending_tool_manifest(
    input_items: list[JsonValue],
    *,
    stored_count: int,
    pending_tool_calls: Mapping[str, str],
    canonical_lite_developer_index: int | None = None,
    codex_context_all_turns: bool = False,
) -> bool:
    """Return whether the suffix before the first assistant boundary exactly settles the manifest."""

    if not pending_tool_calls:
        return True
    if stored_count <= 0 or len(input_items) <= stored_count:
        return False
    prefix_state = _direct_tool_call_prefix_state(
        input_items[:stored_count],
        allow_historical_developer_interleave=True,
        canonical_lite_developer_index=canonical_lite_developer_index,
        codex_context_all_turns=codex_context_all_turns,
    )
    if prefix_state is None:
        return False
    prefix_pending_calls, prefix_seen_call_ids = prefix_state
    expected = {call_id: _manifest_call_type(value) for call_id, value in pending_tool_calls.items()}
    prefix_pending = {call_id: call_type for call_type, call_id in prefix_pending_calls}
    if prefix_pending:
        if not _pending_prefix_matches_manifest(input_items[:stored_count], prefix_pending, pending_tool_calls):
            return False
    elif prefix_seen_call_ids & pending_tool_calls.keys():
        return False
    settled_calls: dict[str, str] = {}
    settled_outputs: dict[str, str] = {}
    settled_output_order: list[tuple[str, str]] = []
    for item in input_items[stored_count:]:
        if not isinstance(item, dict):
            return False
        item_type = item.get("type")
        if item_type in (None, "message") and item.get("role") == "assistant":
            break
        if isinstance(item_type, str) and item_type in _TOOL_CALL_TYPES:
            call_id = item.get("call_id")
            if isinstance(call_id, str) and call_id:
                settled_calls[call_id] = item_type
            continue
        if isinstance(item_type, str):
            call_type = _TOOL_CALL_TYPE_BY_OUTPUT_TYPE.get(item_type)
            if call_type is not None:
                call_id = item.get("call_id")
                if isinstance(call_id, str) and call_id:
                    settled_outputs[call_id] = call_type
                    settled_output_order.append((call_type, call_id))
    if prefix_pending:
        return not settled_calls and settled_output_order == list(prefix_pending_calls)
    return settled_calls == expected and settled_outputs == expected


def _suffix_has_response_owned_prefix_settling_output_ids(
    suffix: list[JsonValue],
    *,
    prefix_pending: Mapping[str, str],
    pending_tool_calls: Mapping[str, str] | None,
    codex_context_all_turns: bool = False,
) -> bool:
    if (
        len(suffix) == 3
        and isinstance(suffix[1], dict)
        and _fresh_developer_message_is_transparent(suffix[1])
        and _fresh_developer_interleave_is_bounded(suffix, index=1)
    ):
        suffix = [suffix[0], suffix[2]]
    fresh_calls: set[tuple[str, str]] = set()
    for item in suffix:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        call_type = _TOOL_CALL_TYPE_BY_OUTPUT_TYPE.get(item_type if isinstance(item_type, str) else "")
        call_id = item.get("call_id")
        if (
            isinstance(item_type, str)
            and item_type in _TOOL_CALL_TYPES
            and _is_nonblank_string(call_id)
            and item.get("status") in (None, "completed")
            and _caller_is_self_contained(item)
            and _tool_call_is_self_contained(item_type, item)
        ):
            fresh_calls.add((item_type, cast(str, call_id)))
        if (
            call_type is not None
            and _is_nonblank_string(call_id)
            and (
                prefix_pending.get(cast(str, call_id)) == call_type
                or (
                    pending_tool_calls is not None
                    and _manifest_call_type(pending_tool_calls.get(cast(str, call_id), "")) == call_type
                    and (prefix_pending or (call_type, cast(str, call_id)) not in fresh_calls)
                )
            )
            and "id" in item
            and not (
                codex_context_all_turns
                and item_type in {"function_call_output", "custom_tool_call_output"}
                and _is_codex_local_item_id(
                    item.get("id"),
                    "fco_" if item_type == "function_call_output" else "ctco_",
                )
            )
        ):
            return True
    return False


def responses_suffix_has_response_owned_prefix_settling_output_ids(
    input_items: list[JsonValue],
    *,
    stored_count: int,
    pending_tool_calls: Mapping[str, str] | None,
    codex_context_all_turns: bool = False,
) -> bool:
    """Return whether raw suffix outputs settling pending manifest calls carry response-owned IDs."""

    if stored_count <= 0 or len(input_items) <= stored_count or not pending_tool_calls:
        return False
    return _suffix_has_response_owned_prefix_settling_output_ids(
        input_items[stored_count:],
        prefix_pending={},
        pending_tool_calls=pending_tool_calls,
        codex_context_all_turns=codex_context_all_turns,
    )


def responses_input_suffix_has_response_owned_prefix_settling_output_ids(
    input_items: list[JsonValue],
    *,
    stored_count: int,
    pending_tool_calls: Mapping[str, str] | None,
    codex_context_all_turns: bool = False,
) -> bool:
    """Return whether raw prefix-settling outputs carry response-owned IDs.

    This runs on the raw client body before projection, so the canonical
    Responses-Lite developer position is recomputed against the raw items. An
    unparseable prefix or a conflicting recorded manifest fails closed. Pending calls count even
    without a manifest. A recorded call can be supplied freshly in the suffix
    only when the raw prefix has no pending calls.
    """

    if stored_count <= 0 or len(input_items) <= stored_count:
        return False
    prefix_state = _direct_tool_call_prefix_state(
        input_items[:stored_count],
        allow_historical_developer_interleave=True,
        canonical_lite_developer_index=_canonical_lite_developer_index(
            input_items,
            stored_count=stored_count,
            codex_context_all_turns=codex_context_all_turns,
        ),
        codex_context_all_turns=codex_context_all_turns,
    )
    if prefix_state is None:
        return True
    prefix_pending_calls, _prefix_seen_call_ids = prefix_state
    prefix_pending = {call_id: call_type for call_type, call_id in prefix_pending_calls}
    if (
        prefix_pending
        and pending_tool_calls is not None
        and not _pending_prefix_matches_manifest(
            input_items[:stored_count], prefix_pending, pending_tool_calls, allow_legacy_types=True
        )
    ):
        return True
    if not prefix_pending and not pending_tool_calls:
        return False
    return _suffix_has_response_owned_prefix_settling_output_ids(
        input_items[stored_count:],
        prefix_pending=prefix_pending,
        pending_tool_calls=pending_tool_calls,
        codex_context_all_turns=codex_context_all_turns,
    )


def responses_untrimmed_suffix_has_same_owner_full_history_context(
    input_items: list[JsonValue],
    *,
    stored_count: int,
    pending_tool_calls: Mapping[str, str] | None = None,
) -> bool:
    """Return whether an untrimmed suffix extending a stored prefix retains prior context.

    Used when codex-lb itself injected ``previous_response_id`` onto an
    unanchored request and trimmed the matching stored prefix: normal Codex
    multi-turn histories with mid-conversation developer controls, output
    annotations, or parallel tool calls can fail the strict account-neutral
    prefix parser even though the client sent the full history. User-only
    resends without prior assistant/reasoning/tool-output context still fail
    closed, suffix tool outputs settling prefix or manifest calls with
    response-owned ``id`` fields remain rejected, and every pending tool call
    in ``pending_tool_calls`` must be settled across the prefix and suffix.
    """

    if stored_count <= 0 or len(input_items) <= stored_count:
        return False
    suffix = input_items[stored_count:]
    has_prior_context = any(
        isinstance(item, dict)
        and (
            (item.get("type") in (None, "message") and item.get("role") == "assistant")
            or (item.get("type") in _TOOL_CALL_TYPE_BY_OUTPUT_TYPE and not _is_host_automation_heartbeat_input(item))
            or item.get("type") in {"reasoning", "compaction", "agent_message"}
        )
        for item in suffix
    )
    if not has_prior_context:
        return False
    prefix_pending_calls: dict[str, str] = {}
    prefix_seen_call_ids: set[str] = set()
    for item in input_items[:stored_count]:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        call_id = item.get("call_id")
        if not isinstance(item_type, str) or not _is_nonblank_string(call_id):
            continue
        call_id_str = cast(str, call_id)
        if item_type in _TOOL_CALL_TYPES:
            prefix_seen_call_ids.add(call_id_str)
            prefix_pending_calls[call_id_str] = item_type
        elif (resolved_call_type := _TOOL_CALL_TYPE_BY_OUTPUT_TYPE.get(item_type)) is not None and not (
            _is_host_automation_heartbeat_input(item)
        ):
            if prefix_pending_calls.get(call_id_str) == resolved_call_type:
                prefix_pending_calls.pop(call_id_str, None)
    if _suffix_has_response_owned_prefix_settling_output_ids(
        suffix,
        prefix_pending=prefix_pending_calls,
        pending_tool_calls=pending_tool_calls,
    ):
        return False
    if pending_tool_calls is None:
        # Without a persisted manifest, tool calls/outputs (or reasoning-only
        # fragments) cannot prove no parallel call was omitted unless a later
        # completed assistant message closes the tool loop.
        if prefix_pending_calls:
            return False
        retained_assistant_after_tools = False
        open_suffix_calls: dict[str, str] = {}
        for item in suffix:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type in (None, "message") and item.get("role") == "assistant":
                if open_suffix_calls:
                    return False
                retained_assistant_after_tools = item.get("status") in (None, "completed")
                continue
            if not isinstance(item_type, str):
                continue
            call_id = item.get("call_id")
            if item_type in _TOOL_CALL_TYPES:
                if not _is_nonblank_string(call_id):
                    return False
                open_suffix_calls[cast(str, call_id)] = item_type
                retained_assistant_after_tools = False
            elif (resolved_call_type := _TOOL_CALL_TYPE_BY_OUTPUT_TYPE.get(item_type)) is not None and not (
                _is_host_automation_heartbeat_input(item)
            ):
                if not _is_nonblank_string(call_id) or open_suffix_calls.get(cast(str, call_id)) != resolved_call_type:
                    return False
                open_suffix_calls.pop(cast(str, call_id), None)
        return retained_assistant_after_tools and not open_suffix_calls
    expected = {call_id: _manifest_call_type(value) for call_id, value in pending_tool_calls.items()}
    if prefix_pending_calls:
        if prefix_pending_calls != expected:
            return False
    elif prefix_seen_call_ids & expected.keys():
        return False
    pending_in_suffix = dict(prefix_pending_calls)
    open_manifest_calls: set[str] = {call_id for call_id in prefix_pending_calls if call_id in expected}
    seen_manifest_calls: dict[str, str] = {}
    settled_manifest_calls: dict[str, str] = {}
    for item in suffix:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type in (None, "message") and item.get("role") == "assistant":
            if open_manifest_calls:
                return False
            continue
        if not isinstance(item_type, str):
            continue
        call_id = item.get("call_id")
        if not _is_nonblank_string(call_id):
            if item_type in _TOOL_CALL_TYPES:
                return False
            continue
        call_id_str = cast(str, call_id)
        if item_type in _TOOL_CALL_TYPES:
            if call_id_str in expected:
                if (
                    prefix_pending_calls
                    or call_id_str in seen_manifest_calls
                    or call_id_str in prefix_seen_call_ids
                    or item.get("status") not in (None, "completed")
                ):
                    return False
                seen_manifest_calls[call_id_str] = item_type
                open_manifest_calls.add(call_id_str)
            pending_in_suffix[call_id_str] = item_type
        elif (resolved_call_type := _TOOL_CALL_TYPE_BY_OUTPUT_TYPE.get(item_type)) is not None and not (
            _is_host_automation_heartbeat_input(item)
        ):
            if pending_in_suffix.get(call_id_str) == resolved_call_type and item.get("status") in (
                None,
                "completed",
                "failed",
            ):
                pending_in_suffix.pop(call_id_str, None)
                if call_id_str in expected:
                    if call_id_str in settled_manifest_calls:
                        return False
                    settled_manifest_calls[call_id_str] = resolved_call_type
                    open_manifest_calls.discard(call_id_str)
            elif call_id_str in expected:
                return False
    if pending_in_suffix:
        return False
    if prefix_pending_calls:
        return settled_manifest_calls == expected
    return seen_manifest_calls == expected and settled_manifest_calls == expected


def _is_same_owner_agent_message(item: JsonValue) -> bool:
    """Recognize opaque Codex subagent input without claiming account portability."""
    if not isinstance(item, dict) or item.get("type") != "agent_message":
        return False
    if item.keys() - {"type", "id", "author", "recipient", "content", _INTERNAL_CHAT_MESSAGE_METADATA_FIELD}:
        return False
    if not _is_nonblank_string(item.get("author")) or not _is_nonblank_string(item.get("recipient")):
        return False
    if "id" in item and not _is_nonblank_string(item["id"]):
        return False
    metadata = item.get(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD)
    if metadata is not None and not isinstance(metadata, dict):
        return False
    content = item.get("content")
    if not isinstance(content, list) or not content:
        return False
    for part in content:
        if not isinstance(part, dict):
            return False
        if part.get("type") == "input_text":
            if part.keys() != {"type", "text"} or not _is_nonblank_string(part.get("text")):
                return False
        elif part.get("type") == "encrypted_content":
            if part.keys() != {"type", "encrypted_content"} or not _is_nonblank_string(part.get("encrypted_content")):
                return False
        else:
            return False
    return True


def _direct_tool_call_prefix_state(
    input_items: list[JsonValue],
    *,
    allow_historical_developer_interleave: bool = False,
    canonical_lite_developer_index: int | None = None,
    codex_context_all_turns: bool = False,
) -> tuple[deque[tuple[str, str]], set[str]] | None:
    pending_calls: deque[tuple[str, str]] = deque()
    seen_call_ids: set[str] = set()
    # A pending window opens when ``pending_calls`` becomes non-empty and closes when it
    # drains. Historical interleaving is proven only for a window that never held more than
    # one outstanding call and never consumed more than one developer message.
    pending_window_developer_seen = False
    pending_window_held_parallel_calls = False
    for index, item in enumerate(input_items):
        if not isinstance(item, dict):
            return None
        item_type_value = item.get("type")
        if item_type_value is not None and not isinstance(item_type_value, str):
            return None
        item_type = item_type_value if isinstance(item_type_value, str) else None
        if _is_host_automation_heartbeat_input(item):
            if pending_calls:
                return None
            continue
        if codex_context_all_turns and item_type == "configuration_update":
            if pending_calls or not _configuration_update_is_account_neutral(item):
                return None
            continue
        if item.get("role") == "developer" and item_type != "additional_tools":
            if codex_context_all_turns:
                developer_message_is_transparent = _codex_developer_message_is_transparent(
                    item,
                    item_type=item_type,
                )
            else:
                developer_message_is_transparent = _historical_pending_developer_message_is_transparent(
                    item,
                    item_type=item_type,
                )
            # Canonical position is proven by the projection against the
            # original input, not by adjacency inside the projected prefix.
            occupies_canonical_lite_position = (
                canonical_lite_developer_index is not None and index == canonical_lite_developer_index
            )
            if developer_message_is_transparent and (
                occupies_canonical_lite_position or (codex_context_all_turns and not pending_calls)
            ):
                continue
            historical_interleave_is_bounded = (
                allow_historical_developer_interleave
                and len(pending_calls) == 1
                and not pending_window_held_parallel_calls
                and not pending_window_developer_seen
            )
            if developer_message_is_transparent and historical_interleave_is_bounded:
                pending_window_developer_seen = True
                continue
            return None
        if item_type in _TOOL_CALL_TYPES:
            if item.get("status") not in (None, "completed"):
                return None
            call_id = item.get("call_id")
            if not _is_nonblank_string(call_id) or call_id in seen_call_ids:
                return None
            call_id_str = cast(str, call_id)
            seen_call_ids.add(call_id_str)
            pending_calls.append((item_type, call_id_str))
            if len(pending_calls) > 1:
                # A window that already spent its interleaved developer message must not
                # become parallel afterwards, otherwise a batch is admitted by ordering the
                # developer message before the second call.
                if pending_window_developer_seen:
                    return None
                pending_window_held_parallel_calls = True
            continue
        call_type = _TOOL_CALL_TYPE_BY_OUTPUT_TYPE.get(item_type or "")
        if call_type is not None:
            if item.get("status") not in (None, "completed", "failed"):
                return None
            call_id = item.get("call_id")
            if not _is_nonblank_string(call_id) or not pending_calls:
                return None
            if pending_calls[0] != (call_type, call_id):
                return None
            pending_calls.popleft()
            if not pending_calls:
                pending_window_developer_seen = False
                pending_window_held_parallel_calls = False
            continue
        if pending_calls and (
            (item_type in (None, "message") and _is_one_of(item.get("role"), _ACCOUNT_NEUTRAL_MESSAGE_ROLES))
            or item_type in {"input_file", "input_image", "input_text"}
        ):
            return None
        # Call-like items outside the supported direct tool-call vocabulary
        # (e.g. computer_call) are tolerated in the prefix but must still
        # surface their IDs for collision checks: a pending call that reuses
        # one of them cannot be proven fresh.
        fallthrough_call_id = item.get("call_id")
        if _is_nonblank_string(fallthrough_call_id):
            seen_call_ids.add(cast(str, fallthrough_call_id))
    return pending_calls, seen_call_ids


def _codex_developer_message_is_transparent(
    item: Mapping[str, JsonValue],
    *,
    item_type: str | None,
) -> bool:
    metadata = item.get(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD)
    item_id = item.get("id")
    return (
        item_type in (None, "message")
        and ("type" not in item or _is_nonblank_string(item.get("type")))
        and item.get("role") == "developer"
        and (item_id is None or _is_codex_local_item_id(item_id, "msg_"))
        and item.get("phase") is None
        and item.get("status") in (None, "completed")
        and (metadata is None or _codex_transcript_metadata_is_account_neutral(metadata))
        and _input_item_has_only_known_fields(item, item_type)
        and _message_has_valid_account_neutral_content(item)
    )


def _configuration_update_is_account_neutral(item: Mapping[str, JsonValue]) -> bool:
    reasoning = item.get("reasoning")
    return (
        item.get("type") == "configuration_update"
        and _input_item_has_only_known_fields(item, "configuration_update")
        and isinstance(reasoning, dict)
        and _reasoning_config_is_account_neutral(reasoning)
    )


def _strip_codex_context_tool_fields(item: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    candidate = dict(item)
    item_type = item.get("type")
    metadata = item.get(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD)
    if metadata is not None:
        if not _codex_transcript_metadata_is_account_neutral(metadata):
            return None
        candidate.pop(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD)
    if item_type in {"function_call", "custom_tool_call"} and "namespace" in item:
        if not _is_nonblank_string(item["namespace"]):
            return None
        candidate.pop("namespace")
    return candidate


def _historical_pending_developer_message_is_transparent(
    item: Mapping[str, JsonValue],
    *,
    item_type: str | None,
) -> bool:
    return (
        item_type in (None, "message")
        and ("type" not in item or _is_nonblank_string(item.get("type")))
        and item.get("role") == "developer"
        and item.get("id") is None
        and item.get("phase") is None
        and item.get("status") in (None, "completed")
        and _internal_chat_message_metadata_is_account_neutral(item.get(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD))
        and _input_item_has_only_known_fields(item, item_type)
        and _message_has_valid_account_neutral_content(item)
    )


def _fresh_developer_interleave_is_bounded(
    input_items: list[JsonValue],
    *,
    index: int,
) -> bool:
    if len(input_items) != 3 or index != 1:
        return False
    preceding_item = input_items[0]
    following_item = input_items[2]
    if not isinstance(preceding_item, dict) or not isinstance(following_item, dict):
        return False
    call_type = preceding_item.get("type")
    output_type = following_item.get("type")
    call_id = preceding_item.get("call_id")
    return (
        call_type == "custom_tool_call"
        and output_type == "custom_tool_call_output"
        and _is_nonblank_string(call_id)
        and following_item.get("call_id") == call_id
    )


def _fresh_developer_message_is_transparent(
    item: Mapping[str, JsonValue],
) -> bool:
    item_type_value = item.get("type")
    item_type = item_type_value if isinstance(item_type_value, str) else None
    metadata = item.get(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD)
    content = item.get("content")
    return (
        ("type" not in item or _is_nonblank_string(item.get("type")))
        and item_type in (None, "message")
        and item.get("role") == "developer"
        and item.get("id") in (None, "")
        and item.get("phase") is None
        and item.get("status") in (None, "completed")
        and isinstance(metadata, dict)
        and _internal_chat_message_metadata_is_account_neutral(metadata)
        and _input_item_has_only_known_fields(item, item_type)
        and isinstance(content, list)
        and len(content) == 1
        and isinstance(content[0], dict)
        and content[0].get("type") == "input_text"
        and _input_content_part_is_self_contained(
            cast(dict[str, JsonValue], content[0]),
            allow_output=False,
        )
    )


def _is_retained_response_message(item: Mapping[str, JsonValue]) -> bool:
    item_type = item.get("type")
    if (
        item_type not in (None, "message")
        or item.get("role") != "assistant"
        or item.get("status") not in (None, "completed")
    ):
        return False
    return _message_has_valid_account_neutral_content(item)


def _is_host_automation_heartbeat_input(item: Mapping[str, JsonValue]) -> bool:
    """Recognize the account-neutral trigger injected by Codex scheduled tasks."""

    if set(item) != _HOST_AUTOMATION_HEARTBEAT_FIELDS:
        return False
    if (
        item.get("type") != "function_call_output"
        or item.get("name") != "automation_update"
        or item.get("namespace") != "codex_app"
    ):
        return False
    output = item.get("output")
    if not isinstance(output, str):
        return False
    if _HOST_AUTOMATION_HEARTBEAT_OUTPUT_RE.fullmatch(output) is None:
        return False
    metadata = item.get(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD)
    if not isinstance(metadata, dict) or set(metadata) != _HOST_AUTOMATION_HEARTBEAT_METADATA_FIELDS:
        return False
    create_time = metadata.get("create_time")
    if not isinstance(create_time, (int, float)) or isinstance(create_time, bool):
        return False
    try:
        finite_create_time = math.isfinite(create_time)
    except OverflowError:
        return False
    return _is_nonblank_string(metadata.get("turn_id")) and finite_create_time and create_time > 0


def _is_fresh_followup_input(item: Mapping[str, JsonValue]) -> bool:
    item_type = item.get("type")
    if item.get("id") not in (None, ""):
        return False
    if not _internal_chat_message_metadata_is_account_neutral(item.get(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD)):
        return False
    if not _input_item_has_only_known_fields(item, item_type if isinstance(item_type, str) else None):
        return False
    if _is_one_of(item_type, _ACCOUNT_NEUTRAL_BARE_INPUT_PART_TYPES):
        return _input_content_part_is_self_contained(item, allow_output=False)
    return (
        item_type in (None, "message")
        and item.get("role") == "user"
        and _message_has_valid_account_neutral_content(item)
    )


def _tool_call_is_self_contained(item_type: str, item: Mapping[str, JsonValue]) -> bool:
    if item.get("status") not in (None, "completed"):
        return False
    if item_type == "function_call":
        return _is_nonblank_string(item.get("name")) and isinstance(item.get("arguments"), str)
    if item_type == "custom_tool_call":
        return _is_nonblank_string(item.get("name")) and isinstance(item.get("input"), str)
    if item_type == "tool_search_call":
        arguments = item.get("arguments")
        return (
            isinstance(arguments, dict)
            and ("execution" not in item or item.get("execution") == "client")
            and not _contains_account_scoped_input_state(arguments)
            and not _contains_mcp_tool_state(arguments)
        )
    operation = item.get("operation")
    patch = item.get("patch")
    input_value = item.get("input")
    if sum(field in item for field in ("operation", "patch", "input")) != 1:
        return False
    if "operation" in item:
        return _apply_patch_operation_is_self_contained(operation)
    if "patch" in item:
        return _is_nonblank_string(patch)
    return _is_nonblank_string(input_value)


def _caller_is_self_contained(item: Mapping[str, JsonValue]) -> bool:
    caller = item.get("caller")
    return caller is None or caller == {"type": "direct"}


def _input_item_has_only_known_fields(item: Mapping[str, JsonValue], item_type: str | None) -> bool:
    if item_type in (None, "message"):
        allowed_fields = _ACCOUNT_NEUTRAL_MESSAGE_FIELDS
    elif item_type in _ACCOUNT_NEUTRAL_CONTENT_FIELDS:
        allowed_fields = _ACCOUNT_NEUTRAL_CONTENT_FIELDS[item_type]
    else:
        allowed_fields = _ACCOUNT_NEUTRAL_INPUT_ITEM_FIELDS.get(item_type or "")
        if allowed_fields is None:
            return False
    status = item.get("status")
    return not any(key not in allowed_fields for key in item) and (
        status is None or (isinstance(status, str) and status in _ACCOUNT_NEUTRAL_ITEM_STATUSES)
    )


def _apply_patch_operation_is_self_contained(operation: JsonValue | None) -> bool:
    if not isinstance(operation, dict):
        return False
    operation_type = operation.get("type")
    allowed_fields = (
        _ACCOUNT_NEUTRAL_APPLY_PATCH_OPERATION_FIELDS.get(operation_type) if isinstance(operation_type, str) else None
    )
    if allowed_fields is None or set(operation) != allowed_fields:
        return False
    return _is_nonblank_string(operation.get("path")) and (
        operation_type == "delete_file" or isinstance(operation.get("diff"), str)
    )


def _tool_output_is_self_contained(item_type: str, item: Mapping[str, JsonValue]) -> bool:
    if item.get("status") not in (None, "completed", "failed"):
        return False
    if item_type == "tool_search_output":
        # Codex serializes ``ToolSearchOutput { call_id, status, execution, tools }``
        # where ``tools`` holds ``LoadableToolSpec`` declarations; there is no
        # ``output`` field, so any other shape cannot originate from Codex.
        return (
            item.get("status") != "failed"
            and ("execution" not in item or item.get("execution") == "client")
            and _tool_search_output_tools_are_account_neutral(item.get("tools"))
        )
    output = item.get("output")
    if isinstance(output, str):
        return True
    if item_type == "apply_patch_call_output":
        return output is None and _is_one_of(item.get("status"), {"completed", "failed"})
    return (
        isinstance(output, list)
        and bool(output)
        and all(
            isinstance(part, dict)
            and _input_content_part_is_self_contained(part, allow_output=False, allow_empty_text=True)
            for part in output
        )
    )


def _is_nonblank_string(value: JsonValue | None) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_one_of(value: JsonValue | None, options: Container[str]) -> bool:
    """Membership for a JSON value: lists/objects in a string slot are never members (and never raise)."""

    return isinstance(value, str) and value in options


def responses_payload_is_account_neutral_fresh_replay(payload: Mapping[str, JsonValue]) -> bool:
    """Return whether a full request can move accounts without stored upstream state."""

    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("context") == "all_turns":
        projected = _codex_context_replay_projection(payload)
        if projected is None:
            return False
        payload = projected

    if payload.get("conversation") not in (None, ""):
        return False
    if payload.get("previous_response_id") not in (None, ""):
        return False
    if payload.get("prompt") not in (None, ""):
        return False
    if any(key not in _RESPONSES_PAYLOAD_FIELDS_WITH_DEDICATED_VALIDATION for key in payload):
        return False
    if not _reasoning_config_is_account_neutral(payload.get("reasoning")):
        return False
    if not _tool_choice_is_account_neutral(payload.get("tool_choice")):
        return False
    if not _text_controls_are_account_neutral(payload.get("text")):
        return False
    if not _client_metadata_is_account_neutral(payload.get("client_metadata")):
        return False

    input_value = payload.get("input")
    if input_value is None or isinstance(input_value, str):
        input_items: list[JsonValue] = []
    elif isinstance(input_value, list):
        input_items = cast(list[JsonValue], input_value)
    else:
        return False
    # ``extract_input_file_ids`` tests item types by set membership; a list or
    # object in the ``type`` slot is not a replayable item and must not raise.
    if any(isinstance(item, dict) and "type" in item and not isinstance(item["type"], str) for item in input_items):
        return False
    if extract_input_file_ids(input_items):
        return False
    if any(
        isinstance(item, dict)
        and isinstance(item.get("type"), str)
        and item.get("type") not in _ACCOUNT_NEUTRAL_INPUT_ITEM_TYPES
        for item in input_items
    ):
        return False
    if not responses_input_items_are_self_contained_fresh_replay(input_items):
        return False
    if not _input_items_have_valid_account_neutral_shape(input_items):
        return False
    if _contains_account_scoped_input_state(input_items):
        return False

    tools = payload.get("tools")
    if tools is None:
        return True
    return _tools_are_account_neutral(tools)


def _reasoning_config_is_account_neutral(reasoning: JsonValue | None) -> bool:
    if reasoning is None:
        return True
    return (
        isinstance(reasoning, dict)
        and all(key in _ACCOUNT_NEUTRAL_REASONING_CONFIG_FIELDS for key in reasoning)
        and all(value is None or isinstance(value, str) for value in reasoning.values())
        and reasoning.get("context") in (None, "all_turns")
    )


def _codex_context_replay_projection(payload: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    """Classify inline client labels without removing anything from the wire body."""

    projected = dict(payload)
    input_value = payload.get("input")
    if not isinstance(input_value, list):
        return projected
    items: list[JsonValue] = []
    for item in input_value:
        if not isinstance(item, dict):
            return None
        candidate = dict(item)
        item_type = item.get("type")
        if item_type is not None and not isinstance(item_type, str):
            return None
        prefixes = {
            "function_call": "fc_",
            "function_call_output": "fco_",
            "custom_tool_call": "ctc_",
            "custom_tool_call_output": "ctco_",
        }
        if item_type == "configuration_update":
            if not _configuration_update_is_account_neutral(item):
                return None
            continue
        if item_type in (None, "message", "additional_tools") or item_type in prefixes:
            identifier = item.get("id")
            if identifier not in (None, ""):
                prefix = prefixes.get(item_type, "at_" if item_type == "additional_tools" else "msg_")
                server_label = item_type in {"function_call", "custom_tool_call"} or (
                    item_type == "message" and item.get("role") == "assistant"
                )
                if not _is_codex_local_item_id(identifier, prefix) and not (
                    server_label
                    and isinstance(identifier, str)
                    and identifier.startswith(prefix)
                    and len(identifier[len(prefix) :]) == 50
                    and all(character in "0123456789abcdef" for character in identifier[len(prefix) :])
                ):
                    return None
                candidate.pop("id")
            metadata = item.get(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD)
            if metadata is not None:
                if item_type == "additional_tools" or not _codex_transcript_metadata_is_account_neutral(metadata):
                    return None
                candidate.pop(_INTERNAL_CHAT_MESSAGE_METADATA_FIELD)
            if item_type in {"function_call", "custom_tool_call"} and "namespace" in item:
                if not _is_nonblank_string(item["namespace"]):
                    return None
                candidate.pop("namespace")
            if item_type in (None, "message") and item.get("role") == "assistant":
                content = item.get("content")
                if isinstance(content, list):
                    projected_content: list[JsonValue] = []
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "output_text":
                            part_copy = dict(part)
                            if "annotations" in part_copy:
                                if part_copy["annotations"] != []:
                                    return None
                                part_copy.pop("annotations")
                            if "logprobs" in part_copy:
                                if part_copy["logprobs"] not in (None, []):
                                    return None
                                part_copy.pop("logprobs")
                            projected_content.append(part_copy)
                        else:
                            projected_content.append(part)
                    candidate["content"] = projected_content
        items.append(candidate)
    projected["input"] = items
    return projected


def _is_codex_local_item_id(value: JsonValue, prefix: str) -> bool:
    if not isinstance(value, str) or not value.startswith(prefix):
        return False
    suffix = value[len(prefix) :]
    try:
        return str(UUID(suffix)) == suffix
    except ValueError:
        return False


def _codex_transcript_metadata_is_account_neutral(value: JsonValue) -> bool:
    if not isinstance(value, dict) or not set(value) <= {
        "turn_id",
        "create_time",
        "content_item_kinds",
        "content_item_metadata",
    }:
        return False
    if "turn_id" in value and not _is_nonblank_string(value["turn_id"]):
        return False
    if "create_time" in value:
        timestamp = value["create_time"]
        if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
            return False
        if timestamp < 0 or (isinstance(timestamp, float) and not isfinite(timestamp)):
            return False
    if "content_item_kinds" in value:
        kinds = value["content_item_kinds"]
        if not isinstance(kinds, list) or not kinds or not all(_is_nonblank_string(kind) for kind in kinds):
            return False
    if "content_item_metadata" in value:
        entries = value["content_item_metadata"]
        if not isinstance(entries, list) or not entries:
            return False
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"provenance"}:
                return False
            provenance = entry["provenance"]
            if not isinstance(provenance, dict) or not provenance:
                return False
            for key, prov_value in provenance.items():
                if not _is_nonblank_string(key):
                    return False
                if not (isinstance(prov_value, bool) or _is_nonblank_string(prov_value)):
                    return False
            if _contains_account_scoped_input_state(entry):
                return False
    return True


def _text_controls_are_account_neutral(text: JsonValue | None) -> bool:
    if text is None:
        return True
    if not isinstance(text, dict) or not set(text) <= {"format", "verbosity"}:
        return False
    verbosity = text.get("verbosity")
    if verbosity is not None and not _is_one_of(verbosity, {"low", "medium", "high"}):
        return False
    format_value = text.get("format")
    if format_value is None:
        return True
    if not isinstance(format_value, dict):
        return False
    format_type = format_value.get("type")
    if _is_one_of(format_type, {"text", "json_object"}):
        return set(format_value) == {"type"}
    if format_type != "json_schema" or not set(format_value) <= {
        "description",
        "name",
        "schema",
        "strict",
        "type",
    }:
        return False
    return (
        _is_nonblank_string(format_value.get("name"))
        and isinstance(format_value.get("schema"), dict)
        and (format_value.get("strict") is None or isinstance(format_value.get("strict"), bool))
        and (format_value.get("description") is None or isinstance(format_value.get("description"), str))
    )


def _client_metadata_is_account_neutral(client_metadata: JsonValue | None) -> bool:
    if client_metadata is None:
        return True
    if not isinstance(client_metadata, dict) or not set(client_metadata) <= _ACCOUNT_NEUTRAL_CLIENT_METADATA_FIELDS:
        return False
    return (
        all(_is_nonblank_string(value) for value in client_metadata.values())
        and client_metadata.get(
            "ws_request_header_x_openai_internal_codex_responses_lite",
            "true",
        )
        == "true"
    )


def _tools_are_account_neutral(tools: JsonValue) -> bool:
    return isinstance(tools, list) and all(
        isinstance(tool, dict) and _tool_declaration_is_account_neutral(tool) for tool in tools
    )


def _tool_search_output_tools_are_account_neutral(tools: JsonValue) -> bool:
    return isinstance(tools, list) and all(
        isinstance(tool, dict) and _loadable_tool_spec_is_account_neutral(tool, allow_namespace=True) for tool in tools
    )


def _loadable_tool_spec_is_account_neutral(tool: Mapping[str, JsonValue], *, allow_namespace: bool) -> bool:
    """Apply the declared-tool rules to a ``LoadableToolSpec`` discovered by tool search.

    Codex emits ``function`` / ``custom`` declarations, optionally grouped under a
    ``namespace`` whose ``tools`` hold the same declarations. ``defer_loading`` is
    a client-side loading hint, so it is accepted as a bool; everything else must
    satisfy the top-level tool declaration rules, including the account-scoped
    state scan that skips JSON-schema ``parameters``.
    """
    tool_type = tool.get("type")
    if tool_type == "namespace":
        nested_tools = tool.get("tools")
        return (
            allow_namespace
            and set(tool) <= _ACCOUNT_NEUTRAL_TOOL_SEARCH_NAMESPACE_FIELDS
            and _is_nonblank_string(tool.get("name"))
            and (tool.get("description") is None or isinstance(tool.get("description"), str))
            and isinstance(nested_tools, list)
            and all(
                isinstance(nested, dict) and _loadable_tool_spec_is_account_neutral(nested, allow_namespace=False)
                for nested in nested_tools
            )
        )
    if not _is_one_of(tool_type, _ACCOUNT_NEUTRAL_TOOL_SEARCH_LOADABLE_TOOL_TYPES):
        return False
    if "defer_loading" in tool and not isinstance(tool.get("defer_loading"), bool):
        return False
    declaration = {key: value for key, value in tool.items() if key != "defer_loading"}
    return _tool_declaration_is_account_neutral(declaration)


def _tool_declaration_is_account_neutral(tool: Mapping[str, JsonValue]) -> bool:
    tool_type = tool.get("type")
    if tool_type == "namespace":
        children = tool.get("tools")
        return (
            set(tool) <= {"type", "name", "description", "tools"}
            and _is_nonblank_string(tool.get("name"))
            and (tool.get("description") is None or isinstance(tool.get("description"), str))
            and isinstance(children, list)
            and bool(children)
            and all(
                isinstance(child, dict)
                and child.get("type") in ("function", "custom")
                and _tool_declaration_is_account_neutral(child)
                for child in children
            )
        )
    if not isinstance(tool_type, str) or tool_type not in _ACCOUNT_NEUTRAL_TOOL_TYPES:
        return False
    if any(key not in _ACCOUNT_NEUTRAL_TOOL_DECLARATION_FIELDS[tool_type] for key in tool):
        return False
    if _contains_account_scoped_tool_state(tool):
        return False
    if tool_type in {"custom", "function"} and not _is_nonblank_string(tool.get("name")):
        return False
    if tool.get("description") is not None and not isinstance(tool.get("description"), str):
        return False
    if tool_type == "function":
        return (tool.get("parameters") is None or isinstance(tool.get("parameters"), dict)) and (
            tool.get("strict") is None or isinstance(tool.get("strict"), bool)
        )
    if tool_type == "custom":
        return _custom_tool_format_is_account_neutral(tool.get("format"))
    return _web_search_tool_options_are_account_neutral(tool_type, tool)


def _web_search_tool_options_are_account_neutral(
    tool_type: str,
    tool: Mapping[str, JsonValue],
) -> bool:
    filters = tool.get("filters")
    if filters is not None:
        if not isinstance(filters, dict) or not set(filters) <= _ACCOUNT_NEUTRAL_WEB_SEARCH_FILTER_FIELDS:
            return False
        allowed_domains = filters.get("allowed_domains")
        if allowed_domains is not None and not (
            isinstance(allowed_domains, list) and all(_is_nonblank_string(domain) for domain in allowed_domains)
        ):
            return False

    search_context_size = tool.get("search_context_size")
    if search_context_size is not None and not _is_one_of(
        search_context_size, _ACCOUNT_NEUTRAL_WEB_SEARCH_CONTEXT_SIZES
    ):
        return False

    user_location = tool.get("user_location")
    if user_location is None:
        return True
    if not isinstance(user_location, dict) or not set(user_location) <= _ACCOUNT_NEUTRAL_WEB_SEARCH_LOCATION_FIELDS:
        return False
    location_type = user_location.get("type")
    if location_type not in (None, "approximate") or (
        tool_type == "web_search_preview" and location_type != "approximate"
    ):
        return False
    return all(value is None or isinstance(value, str) for key, value in user_location.items() if key != "type")


def _tool_choice_is_account_neutral(tool_choice: JsonValue | None) -> bool:
    if tool_choice is None:
        return True
    if isinstance(tool_choice, str):
        return tool_choice in _ACCOUNT_NEUTRAL_TOOL_CHOICE_STRINGS
    if not isinstance(tool_choice, dict) or _contains_account_scoped_tool_state(tool_choice):
        return False
    choice_type = tool_choice.get("type")
    if _is_one_of(choice_type, {"custom", "function"}):
        return set(tool_choice) <= {"name", "type"} and _is_nonblank_string(tool_choice.get("name"))
    if _is_one_of(choice_type, {"web_search", "web_search_preview"}):
        return set(tool_choice) == {"type"}
    if choice_type != "allowed_tools" or set(tool_choice) > {"mode", "tools", "type"}:
        return False
    mode = tool_choice.get("mode")
    allowed = tool_choice.get("tools")
    return (
        _is_one_of(mode, {"auto", "required"})
        and isinstance(allowed, list)
        and bool(allowed)
        and all(isinstance(tool, dict) and _tool_choice_reference_is_account_neutral(tool) for tool in allowed)
    )


def _tool_choice_reference_is_account_neutral(tool: Mapping[str, JsonValue]) -> bool:
    tool_type = tool.get("type")
    if _is_one_of(tool_type, {"custom", "function"}):
        return set(tool) <= {"name", "type"} and _is_nonblank_string(tool.get("name"))
    return _is_one_of(tool_type, {"web_search", "web_search_preview"}) and set(tool) == {"type"}


def _custom_tool_format_is_account_neutral(format_value: JsonValue | None) -> bool:
    if format_value is None:
        return True
    if not isinstance(format_value, dict):
        return False
    format_type = format_value.get("type")
    if format_type == "text":
        return set(format_value) == {"type"}
    return (
        format_type == "grammar"
        and set(format_value) == {"definition", "syntax", "type"}
        and _is_one_of(format_value.get("syntax"), {"lark", "regex"})
        and isinstance(format_value.get("definition"), str)
    )


def _contains_account_scoped_tool_state(value: JsonValue) -> bool:
    pending = [(value, True)]
    while pending:
        current, is_root = pending.pop()
        if isinstance(current, dict):
            if _mapping_has_account_scoped_reference(current):
                return True
            pending.extend(
                (nested, False)
                for key, nested in current.items()
                if not (is_root and current.get("type") == "function" and key == "parameters")
            )
        elif isinstance(current, list):
            pending.extend((nested, False) for nested in current)
    return False


def _input_items_have_valid_account_neutral_shape(input_items: list[JsonValue]) -> bool:
    for item in input_items:
        if not isinstance(item, dict):
            return False
        item_type = item.get("type")
        if _is_one_of(item_type, _ACCOUNT_NEUTRAL_BARE_INPUT_PART_TYPES):
            if not _input_content_part_is_self_contained(item, allow_output=False):
                return False
            continue
        if item_type == "additional_tools":
            if item.get("role") != "developer" or not _tools_are_account_neutral(item.get("tools")):
                return False
            continue
        if item_type not in (None, "message"):
            continue
        if not _message_has_valid_account_neutral_content(item):
            return False
    return True


def _message_has_valid_account_neutral_content(item: Mapping[str, JsonValue]) -> bool:
    role = item.get("role")
    if not _is_one_of(role, _ACCOUNT_NEUTRAL_MESSAGE_ROLES):
        return False
    phase = item.get("phase")
    if phase is not None and not _is_one_of(phase, {"commentary", "final_answer"}):
        return False
    content = item.get("content")
    if role != "assistant" and isinstance(content, str):
        return _is_nonblank_string(content)
    if not isinstance(content, list) or not content:
        return False
    if role == "assistant":
        return all(
            isinstance(part, dict)
            and _is_one_of(part.get("type"), {"output_text", "refusal"})
            and _input_content_part_is_self_contained(part, allow_output=True)
            for part in content
        )
    return all(
        isinstance(part, dict) and _input_content_part_is_self_contained(part, allow_output=False) for part in content
    )


def _input_content_part_is_self_contained(
    part: Mapping[str, JsonValue],
    *,
    allow_output: bool,
    allow_empty_text: bool = False,
) -> bool:
    part_type = part.get("type")
    if not _is_one_of(part_type, _ACCOUNT_NEUTRAL_MESSAGE_CONTENT_TYPES):
        return False
    if any(key not in _ACCOUNT_NEUTRAL_CONTENT_FIELDS[cast(str, part_type)] for key in part):
        return False
    if part_type in {"input_text", "text"}:
        return isinstance(part.get("text"), str) if allow_empty_text else _is_nonblank_string(part.get("text"))
    if allow_output and part_type == "output_text":
        return _is_nonblank_string(part.get("text"))
    if allow_output and part_type == "refusal":
        return _is_nonblank_string(part.get("refusal"))
    if part_type == "input_image":
        return (part.get("detail") is None or isinstance(part.get("detail"), str)) and (
            _url_is_account_neutral(part.get("image_url"), allow_data=True) or _is_nonblank_string(part.get("file_id"))
        )
    if part_type == "input_file":
        return (part.get("filename") is None or isinstance(part.get("filename"), str)) and (
            _is_nonblank_string(part.get("file_data"))
            or _is_nonblank_string(part.get("file_id"))
            or _url_is_account_neutral(part.get("file_url"), allow_data=False)
        )
    return False


def _url_is_account_neutral(value: JsonValue | None, *, allow_data: bool) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        scheme = urlsplit(value).scheme.lower()
    except ValueError:
        return False
    return scheme in ({"data", "http", "https"} if allow_data else {"http", "https"})


def _contains_account_scoped_input_state(value: JsonValue) -> bool:
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            item_type = current.get("type")
            if isinstance(item_type, str) and item_type in _ACCOUNT_SCOPED_HOSTED_INPUT_TYPES:
                return True
            if isinstance(item_type, str) and item_type.startswith("mcp_"):
                return True
            if item_type == "additional_tools" and not _tools_are_account_neutral(current.get("tools")):
                return True
            if item_type == "tool_search_output" and not _tool_search_output_tools_are_account_neutral(
                current.get("tools")
            ):
                return True
            if (
                isinstance(item_type, str)
                and (item_type.endswith("_call") or item_type.endswith("_call_output"))
                and item_type not in _TOOL_CALL_TYPES
                and item_type not in _TOOL_CALL_TYPE_BY_OUTPUT_TYPE
            ):
                return True
            if _mapping_has_account_scoped_reference(current):
                return True
            pending.extend(
                nested
                for key, nested in current.items()
                if not (
                    key == "tools"
                    and isinstance(item_type, str)
                    and item_type in {"additional_tools", "tool_search_output"}
                )
            )
        elif isinstance(current, list):
            pending.extend(current)
    return False


def _contains_mcp_tool_state(value: JsonValue) -> bool:
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            if current.get("type") == "mcp" or _is_nonblank_string(current.get("server_label")):
                return True
            pending.extend(current.values())
        elif isinstance(current, list):
            pending.extend(current)
    return False


def _mapping_has_account_scoped_reference(value: Mapping[str, JsonValue]) -> bool:
    for key in ("file_id", "container_id", "vector_store_id"):
        if value.get(key) not in (None, ""):
            return True
    if value.get("encrypted_content") not in (None, ""):
        return True
    for url_field, allow_data in (("image_url", True), ("file_url", False)):
        url_value = value.get(url_field)
        if url_value not in (None, "") and not _url_is_account_neutral(url_value, allow_data=allow_data):
            return True
    for key in ("file_ids", "vector_store_ids"):
        identifiers = value.get(key)
        if identifiers is not None and identifiers != []:
            return True
    return False


@dataclass(frozen=True, slots=True)
class RelocatedReplayBody:
    """The body a relocation dispatches, and whether the chain is part of it."""

    payload: dict[str, JsonValue]
    carries_durable_items: bool
    """False when the join's overlap consumed the chain and the client's own request is the body."""


def project_durable_transcript_for_account_neutral_fresh_replay(
    transcript: Sequence[object],
    *,
    anchor_response_id: JsonValue | None,
    current_payload: Mapping[str, JsonValue],
    max_turns: int = RELOCATION_TRANSCRIPT_MAX_TURNS,
    max_bytes: int = RELOCATION_TRANSCRIPT_MAX_BYTES,
    max_items: int = RELOCATION_TRANSCRIPT_MAX_ITEMS,
) -> RelocatedReplayBody | None:
    """Rebuild an anchor-free request body from a durable parent-response chain.

    A Codex continuation carries only its new turn plus ``previous_response_id``,
    and that anchor names a response object only the account that produced it can
    resolve. The durable operation spool holds every parent turn's request body
    and the terminal response it produced, so the conversation can be reassembled
    here and offered to another account as a fresh request.

    ``anchor_response_id`` is the anchor ``current_payload`` carries, and the walk
    must end on it. Parent links prove only that these turns follow one another;
    an internally consistent chain from a different conversation satisfies every
    one of them while being somebody else's history. A request that names no
    anchor is joined to the empty chain for the same reason: it would have been
    dispatched to its own account with no prior state either, so a chain loaded
    for some other turn is not its history and cannot be missing from it.

    ``transcript`` is consumed structurally -- ``turn.operation.request_text``,
    ``turn.operation.response_id``, ``turn.operation.parent_response_id``,
    ``turn.operation.event_spool_complete`` and ``turn.events``, oldest turn
    first, matching the order the durable repository returns -- so this module
    stays independent of the persistence layer. The caps are applied to the
    material this rebuild actually consumes rather than left to whichever loader
    fetched the chain. Anything the rebuild cannot prove returns ``None``,
    leaving the caller on the owner-bound behaviour it has without a transcript.

    Every stored request is folded in by ``_join_relocated_input``, the chain's
    and the client's alike, which is what makes a turn that restated the
    conversation harmless: it replaces what it restates instead of repeating it.
    A turn's answer is appended whole, because an answer restates nothing.
    """

    anchor = cast(str, anchor_response_id) if _is_nonblank_string(anchor_response_id) else None
    chain = transcript if anchor is not None else ()
    current_input = current_payload.get("input")
    # A scalar input is the new prompt by itself and there is no way to put turns
    # in front of a string, so an anchored turn has to send items. With nothing
    # to prepend it passes through as the client wrote it, rather than being
    # lifted into a message item the way a chain turn's stored scalar is.
    if len(chain) > max_turns or (chain and not (isinstance(current_input, list) and current_input)):
        return None

    rebuilt: list[_RelocatedItem] = []
    remaining_bytes = max_bytes
    remaining_items = max_items
    expected_parent_response_id: str | None = None
    linked_response_ids: set[str] = set()
    for turn in chain:
        operation = getattr(turn, "operation", None)
        events = getattr(turn, "events", None)
        # Decremented across the whole walk: a bound re-read per turn would let
        # a chain at the turn cap assemble that many times the intended body.
        remaining_bytes -= _durable_turn_byte_size(operation, events)
        if remaining_bytes < 0:
            return None
        response_id = getattr(operation, "response_id", None)
        # Four facts about the stored row, any one of which makes the turn
        # unusable. An unfinished spool holds a fragment of an answer rather than
        # the answer, and a turn with no response id links to nothing. The oldest
        # turn opens the conversation while every later one names the turn before
        # it -- a chain in any other order assembles a conversation that reads
        # backwards while satisfying every structural predicate downstream. And a
        # response id the walk already linked closes a cycle, which the
        # parent-link check alone reads as a well-formed step.
        if (
            not getattr(operation, "event_spool_complete", False)
            or not _is_nonblank_string(response_id)
            or response_id in linked_response_ids
            or getattr(operation, "parent_response_id", None) != expected_parent_response_id
        ):
            return None
        expected_parent_response_id = cast(str, response_id)
        linked_response_ids.add(cast(str, response_id))
        turn_input = _transcript_turn_input_items(operation)
        terminal_output = _terminal_response_output_items(events)
        if turn_input is None or terminal_output is None:
            return None
        # Decremented across the whole walk like the byte bound, and checked
        # before anything is done per item: parsing a turn is bounded by the
        # bytes it holds, but canonicalizing, projecting and joining are not, and
        # one legal turn can carry the whole transcript's items on its own.
        remaining_items -= len(turn_input) + len(terminal_output)
        if remaining_items < 0:
            return None
        # The spool holds these turns as the owner account produced them, item
        # ids and reasoning included, and none of that resolves anywhere else.
        # Emptiness only becomes real here: a turn whose whole answer is
        # response-owned bookkeeping passes the terminal check and then projects
        # away, leaving its question standing with no reply.
        replayable_input = _account_neutral_replay_items(turn_input)
        replayable_answer = _account_neutral_replay_items(terminal_output)
        if not replayable_input or not replayable_answer:
            return None
        _join_relocated_input(rebuilt, replayable_input)
        # The join belongs to stored requests. An answer is what its turn
        # produced, so one that reads like the accumulated tail is a coincidence,
        # and shortening on it deletes a turn the conversation already holds.
        rebuilt.extend((item, _relocation_comparison_key(item)) for item in replayable_answer)
    if expected_parent_response_id != anchor:
        return None

    replay_payload = dict(current_payload)
    replay_payload.pop("previous_response_id", None)
    carries_durable_items = False
    if isinstance(current_input, list):
        # The client's own items cost the same per-item work the chain's do, so
        # the bound covers them too -- refusing to relocate keeps today's
        # behaviour, while exempting them leaves the work this bound exists for
        # unbounded on the one input nobody rebuilt.
        if len(current_input) > remaining_items:
            return None
        # Verbatim. Projection here would be the proxy editing a turn the user
        # just wrote: it drops reasoning and settled search bookkeeping
        # outright, and an item it drops is a message that never reaches the
        # replacement account while the verdict still reports the turn as moved.
        carries_durable_items = _join_relocated_input(rebuilt, cast(list[JsonValue], current_input)) > 0
        replay_payload["input"] = cast(JsonValue, [item for item, _ in rebuilt])
    dispatched_input = replay_payload.get("input")
    # A body with nothing to send is not a turn another account can serve, and
    # calling it movable spends a relocation attempt -- on the ambiguous lane the
    # one-shot budget, which cannot be refilled -- on a dispatch that can only
    # come back as an invalid request.
    if not dispatched_input or (isinstance(dispatched_input, str) and not dispatched_input.strip()):
        return None
    # Anything account-owned that survived projection still fails closed here.
    if not responses_payload_is_account_neutral_fresh_replay(replay_payload):
        return None
    return RelocatedReplayBody(payload=replay_payload, carries_durable_items=carries_durable_items)


_RelocatedItem = tuple[JsonValue, object]
"""One item as the rebuild will dispatch it, paired with the key it is compared on.

Paired rather than kept in a second list so the keys cannot fall out of step
with the items they describe. The join truncates the accumulation, and two lists
truncated separately are one edit away from dropping an item while keeping its
key, which silently shifts every later comparison onto the wrong item. Pairing
also canonicalizes each item exactly once: re-deriving a key per comparison
would put the transcript's whole item count of serialization work into every
step of a search that exists to be quicker than losing the conversation.
"""


def _join_relocated_input(accumulated: list[_RelocatedItem], input_items: list[JsonValue]) -> int:
    """Fold one input into the conversation rebuilt so far; return what survived of the chain.

    The chain is this proxy's own reconstruction of turns the client is not
    sending; ``input_items`` is what is being sent. Where the two overlap the
    client's copy is authoritative, so the overlap comes off the accumulation
    and every incoming item is appended whole. Dropping a chain turn the client
    just re-supplied loses nothing -- the turn is still dispatched, in the
    client's words -- while dropping a client item loses a message the user
    wrote, silently, past every structural check downstream.

    That asymmetry is the whole rule, and it needs no view about what the client
    meant: a client re-sending its last exchange plus a new turn is
    byte-identical to one whose conversation genuinely began at that exchange,
    and both readings come out of here as the same conversation.

    The overlap is measured on comparison keys while the dispatch carries
    ``input_items`` themselves: normalizing to decide what was restated and
    normalizing a body are different acts, and only the first is this one's.
    """

    incoming = [(item, _relocation_comparison_key(item)) for item in input_items]
    overlap = _tail_overlap_length(accumulated, incoming)
    del accumulated[len(accumulated) - overlap :]
    retained = len(accumulated)
    accumulated.extend(incoming)
    return retained


def _relocation_comparison_key(item: JsonValue) -> object:
    """What identifies this item, enumerated positively and to the bottom -- never the form dispatched.

    A message is its role and what was said in it; a tool call is which call it
    is and what it was asked; a tool output is which call it answers and what it
    answered; a tool bundle is which tools it declares. Nothing else is read, so
    how an item was recorded cannot decide whether one input restates another --
    the owner's item id, the ``status`` it was spooled under, the ``phase`` it
    was tagged with, the ``annotations`` on every part the Responses API produces
    and the turn metadata a client echoes back are all absent from the key
    without being named in it.

    Subtracting those instead would have to know every field the wire may carry
    that a recording may drop, which is not a closed set: a field nobody listed
    reads as a difference, and one difference collapses the overlap and
    dispatches the whole conversation twice. What a turn *is* is closed, so
    enumerating that leaves a field nobody thought of ignored by default.

    Every structure under an item is enumerated the same way, because handing one
    to a serializer is that same subtraction one level lower: it makes every
    field inside a content part, a tool declaration or a call's arguments decide
    whether a turn was restated, so a client that rewords a tool description
    between turns has its conversation dispatched twice. The recursion stops at
    the scalars the wire spells inline, and those the strict predicate pins.

    An item type this does not identify, and a structure inside one it cannot
    reach, get a key equal to nothing -- itself included -- so no overlap is
    claimed across it and the rebuild fails closed rather than guessing; the
    strict predicate admits no such item anyway.
    """

    if not isinstance(item, Mapping):
        return object()
    item_type = item.get("type")
    if item_type is None or item_type == "message":
        return ("message", item.get("role"), _relocation_content_identity(item.get("content")))
    if not isinstance(item_type, str):
        return object()
    if item_type in _ACCOUNT_NEUTRAL_BARE_INPUT_PART_TYPES:
        # A part standing on its own is the user's own content, and this rebuild
        # says so itself: a chain turn stored as a scalar is lifted into exactly
        # this message. Keying the two spellings apart would leave the proxy
        # unable to recognise a restatement of a turn it reshaped.
        return ("message", "user", (_relocation_content_part_identity(item),))
    if item_type == "additional_tools":
        return (item_type, item.get("role"), _relocation_declared_tools_identity(item.get("tools")))
    if item_type == "tool_search_call":
        return (
            item_type,
            item.get("call_id"),
            item.get("execution"),
            _relocation_tool_search_arguments_identity(item.get("arguments")),
        )
    if item_type == "tool_search_output":
        return (
            item_type,
            item.get("call_id"),
            item.get("execution"),
            _relocation_tool_search_tools_identity(item.get("tools")),
        )
    if item_type in _TOOL_CALL_TYPES:
        return (item_type, item.get("call_id"), item.get("name"), _relocation_call_arguments_identity(item))
    if item_type in _TOOL_CALL_TYPE_BY_OUTPUT_TYPE:
        output = item.get("output")
        outcome = item.get("status") if item_type == "apply_patch_call_output" and output is None else None
        return (item_type, item.get("call_id"), _relocation_tool_result_identity(output), outcome)
    return object()


def _relocation_tool_search_arguments_identity(value: JsonValue | None) -> object:
    """Canonical hashable identity for ``tool_search_call.arguments``."""

    if value is None or isinstance(value, (bool, float, int, str)):
        return (type(value).__name__, value)
    if isinstance(value, list):
        return tuple(_relocation_tool_search_arguments_identity(entry) for entry in value)
    if isinstance(value, Mapping):
        return tuple(
            sorted((str(key), _relocation_tool_search_arguments_identity(nested)) for key, nested in value.items())
        )
    return object()


def _relocation_tool_search_tools_identity(tools: JsonValue | None) -> object:
    if not isinstance(tools, list):
        return object()
    return tuple(_relocation_loadable_tool_identity(tool, allow_namespace=True) for tool in tools)


def _relocation_loadable_tool_identity(tool: JsonValue, *, allow_namespace: bool) -> object:
    if not isinstance(tool, Mapping):
        return object()
    tool_type = tool.get("type")
    if tool_type == "namespace":
        nested_tools = tool.get("tools")
        if not allow_namespace or not isinstance(nested_tools, list):
            return object()
        return (
            "namespace",
            tool.get("name"),
            tuple(_relocation_loadable_tool_identity(nested, allow_namespace=False) for nested in nested_tools),
        )
    if not _is_one_of(tool_type, _ACCOUNT_NEUTRAL_TOOL_SEARCH_LOADABLE_TOOL_TYPES):
        return object()
    return (tool_type, tool.get("name"))


def _relocation_declared_tools_identity(tools: JsonValue | None) -> object:
    """Which tools a bundle declares, not how it described them.

    A declaration's description, strictness, parameter schema, custom format and
    search options configure a tool that is already named by what it is and what
    it is called, and a client may reword any of them between turns while
    declaring the same tools. They are also where a positive enumeration has to
    stop: a parameter schema is an open structure, so reading it at all means
    reading it whole.
    """

    if not isinstance(tools, list):
        return object()
    return tuple(_relocation_tool_declaration_identity(tool) for tool in tools)


def _relocation_tool_declaration_identity(tool: JsonValue) -> object:
    if not isinstance(tool, Mapping) or not _is_one_of(tool.get("type"), _ACCOUNT_NEUTRAL_TOOL_TYPES):
        return object()
    # The hosted search tools carry no name, so for them the type is all of it.
    return (tool.get("type"), tool.get("name"))


def _relocation_call_arguments_identity(item: Mapping[str, JsonValue]) -> object:
    """What a call asked, read from every slot the wire may spell it in.

    Which slot a tool uses depends on the tool -- ``arguments`` for a function,
    ``input`` for a custom tool, one of ``operation``, ``patch`` or ``input`` for
    an apply-patch call -- so all four are read together and the identity does
    not depend on knowing which.
    """

    return (
        _relocation_opaque_identity(item.get("arguments")),
        _relocation_opaque_identity(item.get("input")),
        _relocation_opaque_identity(item.get("patch")),
        _relocation_apply_patch_operation_identity(item.get("operation")),
    )


def _relocation_opaque_identity(value: JsonValue | None) -> object:
    """A slot the wire hands over as one blob, or nothing when it holds a structure.

    These are the slots a client is free to fill with anything -- a call's
    arguments, a patch, a tool's result -- so they are where a structure the
    enumeration cannot walk actually turns up. Comparing one on its raw form is
    the thing this key does not do, at any depth, so an object here makes the
    item unidentifiable; the strict predicate declines such a body in any case.
    """

    return value if value is None or isinstance(value, (bool, float, int, str)) else object()


def _relocation_apply_patch_operation_identity(operation: JsonValue | None) -> object:
    """Which file an apply-patch call edits, and how, per operation kind."""

    if operation is None:
        return None
    if not isinstance(operation, Mapping) or not _is_one_of(
        operation.get("type"), _ACCOUNT_NEUTRAL_APPLY_PATCH_OPERATION_FIELDS
    ):
        return object()
    # A deletion names no diff; reading the slot anyway keeps the three kinds on
    # one shape and costs a ``None``.
    return (operation.get("type"), operation.get("path"), operation.get("diff"))


def _relocation_tool_result_identity(output: JsonValue | None) -> object:
    """What a call answered: the text it returned, or the parts it returned."""

    if isinstance(output, list):
        return tuple(_relocation_content_part_identity(part) for part in output)
    return _relocation_opaque_identity(output)


def _relocation_content_identity(content: JsonValue | None) -> object:
    # The wire spells a single stretch of text either as the string itself or as
    # one part holding it, and a chain turn whose stored input was a scalar is
    # rebuilt into the second spelling, so both have to name the same content.
    if isinstance(content, str):
        return (("text", content),)
    if not isinstance(content, list):
        return object()
    return tuple(_relocation_content_part_identity(part) for part in content)


def _relocation_content_part_identity(part: JsonValue) -> object:
    if not isinstance(part, Mapping):
        return object()
    part_type = part.get("type")
    if _is_one_of(part_type, _RELOCATION_TEXT_PART_TYPES):
        # Which of the three spellings a part uses is a function of where it sits
        # rather than of what it says, and the role that decides it is already in
        # the message's own identity.
        return ("text", part.get("text"))
    if part_type == "refusal":
        return ("refusal", part.get("refusal"))
    if part_type == "input_image":
        return ("input_image", part.get("file_id"), part.get("image_url"))
    if part_type == "input_file":
        return ("input_file", part.get("file_data"), part.get("file_id"), part.get("file_url"))
    return object()


def _tail_overlap_length(accumulated: Sequence[_RelocatedItem], incoming: Sequence[_RelocatedItem]) -> int:
    """The longest tail of ``accumulated`` that ``incoming`` restates from its start.

    Anchored at both ends deliberately. A match anywhere else is a coincidence
    -- a client whose new message happens to repeat something said earlier -- and
    a coincidence must shorten nothing, because the item it would remove is one
    the user just wrote. The longest match wins so that the boundary lands where
    the restatement actually ends rather than inside it.

    Read off the prefix function of ``incoming + sentinel + accumulated tail``,
    whose last entry is that longest match by construction, since no border can
    straddle a sentinel occurring in neither side. Cutting the accumulation to
    the incoming length first -- no longer overlap can exist -- makes one fold
    linear in what it was handed and the walk linear in the transcript's items,
    the bound neither the turn cap nor the byte cap gives because neither counts
    items.
    """

    window = min(len(accumulated), len(incoming))
    scanned: list[object] = [
        *(key for _, key in incoming[:window]),
        _OVERLAP_SENTINEL,
        *(key for _, key in accumulated[len(accumulated) - window :]),
    ]
    borders = [0] * len(scanned)
    border = 0
    for index in range(1, len(scanned)):
        while border and scanned[index] != scanned[border]:
            border = borders[border - 1]
        if scanned[index] == scanned[border]:
            border += 1
        borders[index] = border
    return border


def _durable_turn_byte_size(operation: object, events: object) -> int:
    """The stored bytes one chain turn contributes, counted as the spool stores them."""

    request_text = getattr(operation, "request_text", None)
    turn_bytes = len(request_text.encode("utf-8")) if isinstance(request_text, str) else 0
    if isinstance(events, Sequence) and not isinstance(events, (str, bytes, bytearray)):
        turn_bytes += sum(len(event.encode("utf-8")) for event in events if isinstance(event, str))
    return turn_bytes


def _account_neutral_replay_items(input_items: list[JsonValue]) -> list[JsonValue] | None:
    """``input_items`` with their former owner's response-owned bookkeeping removed.

    Beyond the shared projection this drops ``annotations``, which the Responses
    API attaches to every assistant ``output_text`` part it produces. The strict
    predicate does not admit the field, and widening it there would also widen
    what the already-shipped fresh-replay admission accepts, so the rebuild edits
    the items it owns instead. A populated list names file, container-file and
    URL citations minted against the account that produced the turn, and nothing
    resolves those elsewhere, so it keeps the turn owner-bound.
    """

    projected_items: list[JsonValue] = []
    for item in input_items:
        projected_item = _project_account_neutral_replay_item(item, preserve_developer_message_ids=False)
        if projected_item is None:
            continue
        without_annotations = _content_without_portable_annotations(projected_item)
        if without_annotations is None:
            return None
        projected_items.append(without_annotations)
    return projected_items


def _content_without_portable_annotations(item: JsonValue) -> JsonValue | None:
    if not isinstance(item, dict) or not isinstance(item.get("content"), list):
        return item
    parts: list[JsonValue] = []
    for part in cast(list[JsonValue], item["content"]):
        if not isinstance(part, dict) or _ANNOTATIONS_FIELD not in part:
            parts.append(part)
            continue
        if part[_ANNOTATIONS_FIELD] != []:
            return None
        parts.append({key: value for key, value in part.items() if key != _ANNOTATIONS_FIELD})
    return {**item, "content": cast(JsonValue, parts)}


def responses_request_frame_payload(request_text: str) -> dict[str, JsonValue] | None:
    """Return the Responses body inside a stored or live request frame.

    The session bridge holds the exact upstream frame, which wraps the body in a
    ``response.create`` envelope; the direct paths hold the body alone. Any other
    envelope is not a turn this rebuild knows how to replay.
    """

    try:
        payload = json.loads(request_text)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if "type" in payload and payload["type"] != _RESPONSE_CREATE_EVENT_TYPE:
        return None
    return {key: value for key, value in payload.items() if key != "type"}


def _transcript_turn_input_items(operation: object) -> list[JsonValue] | None:
    """One chain turn's stored input, or ``None`` when the row stored no turn.

    A body that parses but names nothing to replay is not a turn that
    contributed nothing: it is a hole where a turn should be, and the assembled
    conversation cannot tell the two apart afterwards.
    """

    request_text = getattr(operation, "request_text", None)
    if not isinstance(request_text, str):
        return None
    payload = responses_request_frame_payload(request_text)
    if payload is None:
        return None
    turn_input = payload.get("input")
    if isinstance(turn_input, str):
        # A stored scalar input is that turn's whole user message and loses
        # nothing by taking the item form the rebuilt chain concatenates. The
        # client's own scalar is left alone under the same lossless transform,
        # because the chain is this proxy's reconstruction and its shape is the
        # proxy's to choose, while the client's body is dispatched as written.
        message: JsonValue = {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": turn_input}],
        }
        return [message] if turn_input.strip() else None
    return cast(list[JsonValue], turn_input) if isinstance(turn_input, list) and turn_input else None


def _terminal_response_output_items(events: object) -> list[JsonValue] | None:
    """One turn's answer, or ``None`` when the turn never settled on one.

    A turn is material for the rebuild only when its spool carries a terminal
    that reports an answer. ``response.failed`` and a transport ``error`` frame
    are terminals too, and they are deliberately not in that set: admitting one
    would let a turn the owner account failed be rebuilt as the assistant's
    reply, which is the one reading of the spool that invents content rather
    than losing it.

    An abandoned attempt leaves its item frames behind. It ends explicitly at
    one of those failure terminals, or -- the shape production actually
    produces -- it dies mid-stream and is recognisable only by the replacement's
    ``response.created``. Either marker starts the accumulation over, so the
    abandoned generation cannot be reported as part of this turn's answer.

    Some upstream versions omit ``response.output`` from a ``response.incomplete``
    terminal while still emitting every ``response.output_item.done`` frame; the
    accumulated items are complete enough to preserve that turn's context. A
    terminal carrying no response object at all proves nothing about either, and
    an answer that is empty is not an answer, so both fail closed as a missing
    terminal does.

    The spool stores each frame as the upstream wrote it, so the shared SSE field
    parser reads it: only CR, LF and CRLF end a line, and a multi-line ``data:``
    field joins with LF. ``str.splitlines`` would additionally break on U+2028,
    U+2029, NEL, VT, FF and the file/group/record separators, all of which are
    legal unescaped inside a JSON string -- one of them in a model's answer would
    leave the turn with no readable terminal and refuse a rebuild the material
    fully supports.
    """

    if not isinstance(events, Sequence) or isinstance(events, (str, bytes, bytearray)):
        return None
    completed_items: list[JsonValue] = []
    for event_text in events:
        if not isinstance(event_text, str):
            continue
        event_payload = parse_sse_data_json(event_text)
        if event_payload is None:
            continue
        event_type = event_payload.get("type")
        if not isinstance(event_type, str):
            return None
        if event_type in _ANSWERED_TERMINAL_EVENT_TYPES:
            response = event_payload.get("response")
            if not isinstance(response, dict):
                return None
            if "output" not in response:
                return completed_items or None
            output = response["output"]
            return cast(list[JsonValue], output) if isinstance(output, list) and output else None
        if event_type == _ATTEMPT_START_EVENT_TYPE or event_type in _ABANDONED_TERMINAL_EVENT_TYPES:
            completed_items.clear()
        elif event_type == _RESPONSE_OUTPUT_ITEM_DONE_EVENT_TYPE:
            item = event_payload.get("item")
            if isinstance(item, dict):
                completed_items.append(cast(JsonValue, item))
    return None
