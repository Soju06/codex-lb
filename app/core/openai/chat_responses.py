from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal, Self, TypedDict, cast

from pydantic import BaseModel, ConfigDict, ValidationError

from app.core.errors import (
    OpenAIErrorParam,
    is_previous_response_not_found_public_shape,
    previous_response_stream_incomplete_error,
    sanitize_public_error_detail,
)
from app.core.openai.dispatch_recovery import (
    CHAT_TRANSPORT_TERMINAL_CODES,
    DISPATCH_RECOVERY_FIELD,
    chat_dispatch_detail,
)
from app.core.openai.models import OpenAIError, OpenAIErrorEnvelope, ResponseUsage
from app.core.openai.parsing import classify_event_type
from app.core.types import JsonValue
from app.core.utils.json_guards import is_json_mapping
from app.core.utils.sse import ParsedSseBlock, format_sse_data, parse_sse_data_json


class ChatToolCallFunction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    arguments: str | None = None


class ChatToolCallDelta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    id: str | None = None
    type: str = "function"
    function: ChatToolCallFunction | None = None


class ChatChunkDelta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str | None = None
    content: str | None = None
    refusal: str | None = None
    tool_calls: list[ChatToolCallDelta] | None = None


class ChatChunkChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    delta: ChatChunkDelta
    finish_reason: str | None = None


class ChatCompletionChunk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    object: str = "chat.completion.chunk"
    created: int
    model: str
    choices: list[ChatChunkChoice]
    usage: "ChatCompletionUsage | None" = None


class ChatMessageToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    type: str = "function"
    function: ChatToolCallFunction | None = None


class ChatCompletionMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str
    content: str | None = None
    refusal: str | None = None
    tool_calls: list[ChatMessageToolCall] | None = None


class ChatCompletionChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    message: ChatCompletionMessage
    finish_reason: str | None = None


class ChatCompletionUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    prompt_tokens_details: "ChatPromptTokensDetails | None" = None
    completion_tokens_details: "ChatCompletionTokensDetails | None" = None


class ChatPromptTokensDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cached_tokens: int | None = None


class ChatCompletionTokensDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reasoning_tokens: int | None = None


class ChatCompletion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[ChatCompletionChoice]
    usage: ChatCompletionUsage | None = None


ChatCompletionResult = ChatCompletion | OpenAIErrorEnvelope


@dataclass
class ToolCallIndex:
    indexes: dict[str, int] = field(default_factory=dict)
    next_index: int = 0
    output_index_map: dict[int, int] = field(default_factory=dict)

    def index_for_output_index(self, output_index: int | None, call_id: str | None, name: str | None) -> int:
        """Resolve tool call index, preferring output_index mapping when available.

        Always records the resolved index against every routing key that is
        present (``output_index``, ``call_id``/``name``) so a later event for
        the same logical tool call that only carries one of those identifiers
        does not get assigned a new slot. Without this, a stream that first
        routes by ``item_id`` + ``output_index`` and later emits a
        ``call_id``-only event without ``output_index`` (e.g. legacy delta
        formats) would split one tool call into two ``tool_calls[]`` slots and
        reintroduce the duplication this change fixes.
        """
        key = _tool_call_key(call_id, name)
        if output_index is not None and output_index in self.output_index_map:
            idx = self.output_index_map[output_index]
            if key is not None and key not in self.indexes:
                self.indexes[key] = idx
            return idx
        if key is None:
            if output_index is not None:
                idx = self.output_index_map.get(output_index, self.next_index)
                if output_index not in self.output_index_map:
                    self.output_index_map[output_index] = idx
                    self.next_index = max(self.next_index, idx + 1)
                return idx
            return 0
        if key not in self.indexes:
            self.indexes[key] = self.next_index
            self.next_index += 1
        idx = self.indexes[key]
        if output_index is not None and output_index not in self.output_index_map:
            self.output_index_map[output_index] = idx
        return idx

    def peek_index(self, output_index: int | None, routing_id: str | None, name: str | None) -> int:
        if output_index is not None and output_index in self.output_index_map:
            return self.output_index_map[output_index]
        key = _tool_call_key(routing_id, name)
        if key is not None:
            return self.indexes.get(key, self.next_index)
        return self.next_index if output_index is not None else 0

    def register_alias(self, alias_id: str, index: int) -> None:
        """Register an additional ID that maps to the same index."""
        key = f"id:{alias_id}"
        if key not in self.indexes:
            self.indexes[key] = index

    def register_output_index(self, output_index: int, index: int) -> None:
        """Map a Responses API output_index to a tool call index."""
        if output_index not in self.output_index_map:
            self.output_index_map[output_index] = index


class CompletedTool(TypedDict):
    call_id: str
    item_type: Literal["function_call"]
    name: str
    arguments: str


class ChatCompletedToolBlock(ParsedSseBlock):
    """In-process provenance from the HTTP bridge, never read from wire fields."""

    response_id: str | None
    suppressed: bool

    def __new__(
        cls,
        block: str,
        payload: dict[str, JsonValue],
        *,
        response_id: str | None,
        suppressed: bool = False,
    ) -> Self:
        instance = cast(Self, super().__new__(cls, block, payload))
        instance.response_id = response_id
        instance.suppressed = suppressed
        return instance


def raw_response_ids(payload: Mapping[str, JsonValue]) -> tuple[str, ...] | None:
    """Empty is genuinely anonymous; None is malformed or contradictory."""
    values = [payload["response_id"]] if "response_id" in payload else []
    if "response" in payload:
        response = payload["response"]
        if not isinstance(response, dict):
            return None
        if "id" in response:
            values.append(response["id"])
    return _consistent_ids(values)


def _consistent_ids(values: Iterable[JsonValue]) -> tuple[str, ...] | None:
    ids: list[str] = []
    for value in values:
        if not isinstance(value, str) or not value or value != value.strip() or (ids and value != ids[0]):
            return None
        ids.append(value)
    return tuple(ids)


def _present_fields(source: Mapping[str, JsonValue], *keys: str) -> tuple[JsonValue, ...]:
    return tuple(source[key] for key in keys if key in source)


@dataclass(frozen=True)
class _ToolEventIdentity:
    item_aliases: tuple[JsonValue, ...]
    call_aliases: tuple[JsonValue, ...]
    name_aliases: tuple[JsonValue, ...]
    kind_aliases: tuple[JsonValue, ...]
    slot: int | None
    malformed_slot: bool
    compat_call: str | None
    compat_name: str | None
    compat_kind: str | None

    @classmethod
    def from_payload(cls, payload: Mapping[str, JsonValue]) -> Self:
        item = _as_mapping(payload.get("item")) or {}
        candidate = _select_tool_call_candidate(payload)
        delta = _as_mapping(candidate.get("delta")) or {}
        direct_delta = _as_mapping(payload.get("delta")) or {}
        item_delta = _as_mapping(item.get("delta")) or {}

        # The same helpers supply the compatibility precedence and the complete
        # evidence inventory. item.id normally names the item, not the call;
        # when used as a legacy call fallback it also enters the call inventory.
        def direct_calls(source: Mapping[str, JsonValue]) -> tuple[JsonValue, ...]:
            return _present_fields(source, "call_id", "tool_call_id")

        def delta_calls(source: Mapping[str, JsonValue]) -> tuple[JsonValue, ...]:
            return _present_fields(source, "id", "call_id", "tool_call_id")

        def names(source: Mapping[str, JsonValue], fragment: Mapping[str, JsonValue]) -> tuple[JsonValue, ...]:
            return (
                *_present_fields(source, "name", "tool_name"),
                *_present_fields(fragment, "name"),
                *_present_fields(_as_mapping(source.get("function")) or {}, "name"),
                *_present_fields(_as_mapping(fragment.get("function")) or {}, "name"),
            )

        compat_direct = _first_str(*direct_calls(candidate))
        compat_fallback = _first_str(candidate.get("id")) if compat_direct is None else None
        compat_kind = _normalize_tool_kind(_first_str(candidate.get("tool_type"), candidate.get("type")))
        # Root type is the event envelope. Item and structured delta types
        # are tool evidence even when the compatibility projection ignores them.
        kind_aliases = (
            *_present_fields(payload, "tool_type"),
            *_present_fields(item, "tool_type", "type"),
            *_present_fields(direct_delta, "tool_type", "type"),
            *_present_fields(item_delta, "tool_type", "type"),
        )
        value = payload.get("output_index")
        slot = value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
        return cls(
            (*_present_fields(payload, "item_id"), *_present_fields(item, "id")),
            (
                *direct_calls(payload),
                *_present_fields(payload, "id"),
                *direct_calls(item),
                *delta_calls(direct_delta),
                *delta_calls(item_delta),
                *((compat_fallback,) if compat_fallback is not None else ()),
            ),
            (
                *names(payload, direct_delta),
                *names(item, item_delta),
                *_present_fields(direct_delta, "tool_name"),
                *_present_fields(item_delta, "tool_name"),
            ),
            kind_aliases,
            slot,
            "output_index" in payload and slot is None,
            compat_direct or compat_fallback or _first_str(*delta_calls(delta)),
            _first_str(*names(candidate, delta)),
            compat_kind,
        )

    def binding(self) -> _ToolIdentityBinding | None:
        item = _consistent_ids(self.item_aliases)
        call = _consistent_ids(self.call_aliases)
        name = _consistent_ids(self.name_aliases)
        kind = _consistent_ids(
            _normalize_tool_kind(value) if isinstance(value, str) else value for value in self.kind_aliases
        )
        if self.malformed_slot or item is None or call is None or name is None or kind is None:
            return None
        return _ToolIdentityBinding(
            item[0] if item else None,
            self.slot,
            call[0] if call else None,
            name[0] if name else None,
            kind[0] if kind else None,
        )


@dataclass(frozen=True)
class _ToolIdentityBinding:
    item: str | None = None
    slot: int | None = None
    call: str | None = None
    name: str | None = None
    kind: str | None = None

    def merged_with(self, other: _ToolIdentityBinding) -> _ToolIdentityBinding | None:
        if (
            self.item is not None
            and other.item not in (None, self.item)
            or self.slot is not None
            and other.slot not in (None, self.slot)
            or self.call is not None
            and other.call not in (None, self.call)
            or self.name is not None
            and other.name not in (None, self.name)
            or self.kind is not None
            and other.kind not in (None, self.kind)
        ):
            return None
        return _ToolIdentityBinding(
            self.item or other.item,
            self.slot if self.slot is not None else other.slot,
            self.call or other.call,
            self.name or other.name,
            self.kind or other.kind,
        )


def _normalize_tool_kind(value: str | None) -> str | None:
    if value is None or value.startswith("response."):
        return None
    return "function" if value in ("tool_call", "function_call") else value


def is_chat_tool_completion_candidate(payload: Mapping[str, JsonValue]) -> bool:
    item = payload.get("item")
    return (
        not isinstance(item, dict)
        or item.get("type") not in ("message", "reasoning")
        or _is_tool_call_event(payload)
        or any(key in payload for key in ("arguments", "function", "tool_name"))
    )


# Only normalized identity metadata (never arguments or whole frames) is retained.
_MAX_PENDING_TOOL_IDENTITIES = 64
_MAX_PENDING_TOOL_IDENTITY_CHARS = 1024


@dataclass
class _ChatChunkState:
    tool_index: ToolCallIndex = field(default_factory=ToolCallIndex)
    tool_calls: list["ToolCallState"] = field(default_factory=list)
    saw_tool_call: bool = False
    sent_role: bool = False
    tool_identities: dict[int, _ToolIdentityBinding] = field(default_factory=dict)
    identity_ids: dict[str, int] = field(default_factory=dict)
    identity_slots: dict[int, int] = field(default_factory=dict)
    contradictory_identity: bool = False
    pending_identities: set[tuple[_ToolIdentityBinding, bool]] = field(default_factory=set)
    completed: dict[int, tuple[str, CompletedTool]] = field(default_factory=dict)
    invalid_completion: bool = False

    def identity_owners(self, identity: _ToolEventIdentity) -> set[int]:
        owners = {
            index
            for alias in (*identity.item_aliases, *identity.call_aliases)
            if isinstance(alias, str)
            for index in (self.identity_ids.get(alias), self.tool_index.indexes.get(f"id:{alias}"))
            if index is not None
        }
        if identity.slot is not None:
            owners.update(
                index
                for index in (
                    self.identity_slots.get(identity.slot),
                    self.tool_index.output_index_map.get(identity.slot),
                )
                if index is not None
            )
        return owners

    def defer_identity(self, identity: _ToolEventIdentity, *, tool_event: bool) -> None:
        if self.contradictory_identity:
            return
        if (
            not tool_event
            and identity.slot is None
            and not any(isinstance(alias, str) and alias and alias == alias.strip() for alias in identity.item_aliases)
        ):
            return  # An unrelated non-tool add without a stable item/slot cannot claim one.
        evidence = identity.binding()
        if (
            evidence is None
            or (evidence.item is None and evidence.slot is None and evidence.call is None)
            or sum(len(value) for value in (evidence.item, evidence.call, evidence.name, evidence.kind) if value)
            > _MAX_PENDING_TOOL_IDENTITY_CHARS
            or (
                len(self.pending_identities) >= _MAX_PENDING_TOOL_IDENTITIES
                and (evidence, tool_event) not in self.pending_identities
            )
        ):
            self.contradictory_identity = True
            self.pending_identities.clear()
        else:
            self.pending_identities.add((evidence, tool_event))

    def reconcile_pending_identities(self) -> None:
        # Resolve only through independently observed delivery bindings. A match
        # on one locator may expose a conflict on another, but may not supply a
        # missing locator or teach the permissive Chat indexer any aliases.
        # Non-tool observations reserve their locators for collision detection;
        # unlike tool observations, disjoint non-tool records need no delivery.
        for evidence, tool_event in tuple(self.pending_identities):
            owners = {
                self.identity_ids[alias]
                for alias in (evidence.item, evidence.call)
                if alias is not None and alias in self.identity_ids
            }
            if evidence.slot is not None and evidence.slot in self.identity_slots:
                owners.add(self.identity_slots[evidence.slot])
            if not owners:
                continue
            index = next(iter(owners))
            bound = self.tool_identities[index]
            merged = bound.merged_with(evidence)
            if not tool_event or len(owners) != 1 or merged is None:
                self.contradictory_identity = True
                self.pending_identities.clear()
                return
            if any(
                value is not None and value != canonical
                for value, canonical in (
                    (evidence.item, bound.item),
                    (evidence.slot, bound.slot),
                    (evidence.call, bound.call),
                )
            ):
                continue
            self.tool_identities[index] = merged
            self.pending_identities.remove((evidence, tool_event))

    def observe_tool_identity(self, identity: _ToolEventIdentity, index: int, *, projects: bool) -> None:
        # The Chat index is the delivery anchor, not an authority for raw aliases.
        # Commit at most one value per field and never rebind conflicting evidence.
        evidence = identity.binding()
        binding = self.tool_identities.get(index, _ToolIdentityBinding())
        merged = binding.merged_with(evidence) if evidence is not None else None
        prior = self.tool_calls[index] if index < len(self.tool_calls) else None
        if merged is not None and prior is not None:
            delivered = _ToolIdentityBinding(
                call=prior.emitted_call_id, name=prior.emitted_name, kind=prior.emitted_tool_type
            )
            merged = merged.merged_with(delivered)
        if merged is not None and projects:
            projected = _ToolIdentityBinding(
                call=identity.compat_call,
                name=identity.compat_name,
                kind=identity.compat_kind or (prior.tool_type if prior is not None else "function"),
            )
            merged = merged.merged_with(projected)
        if merged is None or self.identity_owners(identity) - {index}:
            self.contradictory_identity = True
            return
        self.tool_identities[index] = merged
        if merged.slot is not None:
            self.identity_slots[merged.slot] = index
        for alias in (merged.item, merged.call):
            if alias is not None:
                self.identity_ids[alias] = index
        if self.pending_identities and not self.contradictory_identity:
            self.reconcile_pending_identities()

    def completion_matches_delivery(self, item: JsonValue, identity: _ToolEventIdentity) -> bool:
        # A done must corroborate independently bound prefix values. It cannot
        # supply missing item/slot evidence or learn ownership from its own projection.
        observed = identity.binding()
        if (
            self.contradictory_identity
            or not isinstance(item, dict)
            or item.get("type") != "function_call"
            or observed is None
            or observed.item is None
            or observed.slot is None
            or not isinstance(call_id := item.get("call_id"), str)
            or observed.call != call_id
        ):
            return False
        index = self.identity_ids.get(call_id)
        if index is None or index >= len(self.tool_calls):
            return False
        bound = self.tool_identities[index]
        return (
            bound.item == observed.item
            and bound.slot == observed.slot
            and bound.merged_with(observed) is not None
            and self.identity_owners(identity) == {index}
            and self.tool_calls[index].emitted_call_id == call_id
        )

    def record_completed_tool(
        self,
        block: ChatCompletedToolBlock,
        item: JsonValue,
        tool: ToolCallState | None,
        *,
        previous: tuple[str | None, str | None, str, str] | None,
    ) -> None:
        if block.response_id is None or block.suppressed or not isinstance(item, dict) or tool is None:
            self.invalid_completion = True
            return
        call_id, name, arguments = item.get("call_id"), item.get("name"), item.get("arguments")
        if (
            item.get("type") != "function_call"
            or ("status" in item and item["status"] != "completed")
            or not isinstance(call_id, str)
            or not call_id.strip()
            or not isinstance(name, str)
            or not name.strip()
            or not isinstance(arguments, str)
            or not _is_arguments_object(arguments)
            or (tool.emitted_call_id, tool.emitted_name, tool.emitted_arguments, tool.emitted_tool_type)
            != (call_id, name, arguments, "function")
            or (
                previous is not None
                and (
                    previous[0] not in (None, call_id)
                    or previous[1] not in (None, name)
                    or not arguments.startswith(previous[2])
                    or previous[3] != "function"
                )
            )
            or tool.index in self.completed
            or any(t["call_id"] == call_id for _, t in self.completed.values())
        ):
            self.invalid_completion = True
            return
        self.completed[tool.index] = (
            block.response_id,
            CompletedTool(call_id=call_id, item_type="function_call", name=name, arguments=arguments),
        )

    def completed_tool_detail(self, payload: Mapping[str, JsonValue]) -> JsonValue:
        response_ids = raw_response_ids(payload)
        # The bridge also attests an anonymous lifetime-limit error only after
        # matching it to exactly one dispatched request. Other terminals must
        # carry the matching response ID.
        anonymous_limit = (
            response_ids == ()
            and payload.get("type") == "error"
            and isinstance(error := payload.get("error"), dict)
            and error.get("code") == "websocket_connection_limit_reached"
        )
        if (
            self.invalid_completion
            or self.contradictory_identity
            or any(tool_event for _, tool_event in self.pending_identities)
            or any(
                (not anonymous_limit and (not response_ids or response_ids[0] != owner))
                or sum(tool.emitted_call_id == entry["call_id"] for tool in self.tool_calls) != 1
                for owner, entry in self.completed.values()
            )
        ):
            return None  # A present, unusable claim is distinct from no completion event.
        result: list[JsonValue] = [
            {
                "call_id": entry["call_id"],
                "item_type": entry["item_type"],
                "name": entry["name"],
                "arguments": entry["arguments"],
            }
            for _, entry in self.completed.values()
        ]
        return result


def strict_tool_json(value: str) -> JsonValue:
    """Reject ambiguous JSON members and non-JSON constants in completion evidence."""

    def unique_fields(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("duplicate JSON member")
        return fields

    def reject_constant(token: str) -> None:
        raise ValueError(token)

    return cast(JsonValue, json.loads(value, object_pairs_hook=unique_fields, parse_constant=reject_constant))


def _is_arguments_object(arguments: str) -> bool:
    try:
        return isinstance(strict_tool_json(arguments), dict)
    except (ValueError, RecursionError):
        return False


@dataclass
class ToolCallDelta:
    index: int
    call_id: str | None
    name: str | None
    arguments: str | None
    tool_type: str | None
    arguments_mode: Literal["append", "replace"] = "append"

    def to_chunk_call(self) -> ChatToolCallDelta:
        function = _build_tool_call_function(self.name, self.arguments)
        return ChatToolCallDelta(
            index=self.index,
            id=self.call_id,
            type=self.tool_type or "function",
            function=function,
        )


@dataclass
class ToolCallState:
    index: int
    call_id: str | None = None
    name: str | None = None
    arguments: str = ""
    tool_type: str = "function"
    emitted_call_id: str | None = None
    emitted_name: str | None = None
    emitted_arguments: str = ""
    emitted_tool_type: str | None = None

    def apply_delta(self, delta: ToolCallDelta) -> None:
        if delta.call_id:
            self.call_id = delta.call_id
        if delta.name:
            self.name = delta.name
        if delta.arguments is not None:
            if delta.arguments_mode == "replace":
                self.arguments = delta.arguments
            elif delta.arguments:
                self.arguments += delta.arguments
        if delta.tool_type:
            self.tool_type = delta.tool_type

    def build_stream_delta(self) -> ToolCallDelta | None:
        call_id = _pending_stream_value(self.emitted_call_id, self.call_id)
        name = _pending_stream_value(self.emitted_name, self.name)
        arguments = _pending_stream_arguments(self.emitted_arguments, self.arguments)
        tool_type = self.tool_type or "function"
        if call_id is None and name is None and arguments is None and self.emitted_tool_type == tool_type:
            return None

        if call_id is not None:
            self.emitted_call_id = self.call_id
        if name is not None:
            self.emitted_name = self.name
        if arguments is not None:
            self.emitted_arguments = self.arguments
        self.emitted_tool_type = tool_type
        return ToolCallDelta(
            index=self.index,
            call_id=call_id,
            name=name,
            arguments=arguments,
            tool_type=tool_type,
        )

    def to_message_tool_call(self) -> ChatMessageToolCall | None:
        function = _build_tool_call_function(self.name, self.arguments or None)
        if self.call_id is None and function is None:
            return None
        return ChatMessageToolCall(
            id=self.call_id,
            type=self.tool_type or "function",
            function=function,
        )


def _build_tool_call_function(name: str | None, arguments: str | None) -> ChatToolCallFunction | None:
    if name is None and arguments is None:
        return None
    return ChatToolCallFunction(name=name, arguments=arguments)


def _parse_data(line: str) -> dict[str, JsonValue] | None:
    return parse_sse_data_json(line)


def iter_chat_chunks(
    lines: Iterable[str],
    model: str,
    *,
    created: int | None = None,
    state: _ChatChunkState | None = None,
    include_usage: bool = False,
) -> Iterable[str]:
    created = created or int(time.time())
    state = state or _ChatChunkState()
    for line in lines:
        if isinstance(line, ChatCompletedToolBlock) and line.suppressed:
            state.invalid_completion = True
            continue
        payload = _parse_data(line)
        if not payload:
            continue
        event_type = classify_event_type(payload)
        if event_type in ("response.output_text.delta", "response.refusal.delta"):
            delta_text = payload.get("delta")
            role = None
            if not state.sent_role:
                role = "assistant"
            if event_type == "response.refusal.delta":
                delta_obj = ChatChunkDelta(
                    role=role,
                    refusal=delta_text if isinstance(delta_text, str) else None,
                )
            else:
                delta_obj = ChatChunkDelta(
                    role=role,
                    content=delta_text if isinstance(delta_text, str) else None,
                )
            chunk = ChatCompletionChunk(
                id="chatcmpl_temp",
                created=created,
                model=model,
                choices=[
                    ChatChunkChoice(
                        index=0,
                        delta=delta_obj,
                        finish_reason=None,
                    )
                ],
            )
            yield _dump_chunk(chunk, include_usage=include_usage)
            if role is not None:
                state.sent_role = True
        item = payload.get("item")
        item_done = event_type == "response.output_item.done"
        tool_event = _is_tool_call_event(payload)
        item_added = event_type == "response.output_item.added"
        identity = _ToolEventIdentity.from_payload(payload) if item_done or item_added or tool_event else None
        completion_event = (
            item_done
            and identity is not None
            and (
                is_chat_tool_completion_candidate(payload)
                # Even inconsistent aliases can claim an existing tool. Do not
                # collapse the aliases before classifying the done event.
                or state.identity_owners(identity)
            )
        )
        matches_delivery = (
            completion_event and identity is not None and state.completion_matches_delivery(item, identity)
        )
        tool_delta = None
        if identity is not None:
            fields = _extract_tool_call_fields(payload, identity) if tool_event else None
            if fields is not None:
                routing_id = identity.compat_call or _first_str(*identity.item_aliases)
                output_index = _resolve_output_index(payload)
                if not item_done:
                    index = state.tool_index.peek_index(output_index, routing_id, identity.compat_name)
                    state.observe_tool_identity(identity, index, projects=True)
                tool_delta = _index_tool_call_delta(payload, state.tool_index, fields, output_index, routing_id)
            elif not item_done and (owners := state.identity_owners(identity)):
                if tool_event and len(owners) == 1:
                    state.observe_tool_identity(identity, next(iter(owners)), projects=False)
                else:
                    state.contradictory_identity = True
            elif not item_done:
                state.defer_identity(identity, tool_event=tool_event)
        tool_state = None
        previous = None
        if tool_delta is not None:
            if tool_delta.index in state.completed:
                state.invalid_completion = True
            if completion_event and tool_delta.index < len(state.tool_calls):
                prior = state.tool_calls[tool_delta.index]
                previous = (prior.call_id, prior.name, prior.arguments, prior.tool_type)
            tool_state = _merge_tool_call_delta(state.tool_calls, tool_delta)
            stream_delta = tool_state.build_stream_delta()
            if stream_delta is not None:
                state.saw_tool_call = True
                role = None
                if not state.sent_role:
                    role = "assistant"
                chunk = ChatCompletionChunk(
                    id="chatcmpl_temp",
                    created=created,
                    model=model,
                    choices=[
                        ChatChunkChoice(
                            index=0,
                            delta=ChatChunkDelta(
                                role=role,
                                tool_calls=[stream_delta.to_chunk_call()],
                            ),
                            finish_reason=None,
                        )
                    ],
                )
                yield _dump_chunk(chunk, include_usage=include_usage)
                if role is not None:
                    state.sent_role = True
        if completion_event:
            if matches_delivery and isinstance(line, ChatCompletedToolBlock):
                state.record_completed_tool(line, item, tool_state, previous=previous)
            else:
                state.invalid_completion = True
        if event_type in ("response.failed", "error"):
            error = None
            if event_type == "response.failed":
                response = payload.get("response")
                if isinstance(response, dict):
                    maybe_error = response.get("error")
                    if isinstance(maybe_error, dict) and maybe_error:
                        error = maybe_error
            else:
                maybe_error = payload.get("error")
                if isinstance(maybe_error, dict) and maybe_error:
                    error = maybe_error
            if error is not None:
                error_mapping = cast(Mapping[str, JsonValue], error)
                parsed_error = _parse_error_mapping(error_mapping)
                if parsed_error is not None and is_previous_response_not_found_public_shape(
                    code=parsed_error.code,
                    param=parsed_error.param_state,
                    message=parsed_error.message,
                ):
                    error_payload = {"error": cast(JsonValue, previous_response_stream_incomplete_error()["error"])}
                else:
                    public_error = sanitize_public_error_detail(error_mapping)
                    public_error.pop(DISPATCH_RECOVERY_FIELD, None)
                    public_error.pop("completed_tools", None)
                    attested = isinstance(line, ParsedSseBlock) and line.chat_transport_terminal
                    code = public_error.get("code")
                    if not attested and isinstance(code, str) and code in CHAT_TRANSPORT_TERMINAL_CODES:
                        public_error["code"] = "stream_incomplete"
                    if (
                        isinstance(line, ParsedSseBlock)
                        and line.chat_dispatch_state is not None
                        and public_error.get("type") == "server_error"
                    ):
                        public_error[DISPATCH_RECOVERY_FIELD] = cast(
                            JsonValue, chat_dispatch_detail(line.chat_dispatch_state)
                        )
                    if attested and (state.completed or state.invalid_completion):
                        error_detail = state.completed_tool_detail(payload)
                        public_error["completed_tools"] = error_detail
                    error_payload = {"error": public_error}
            else:
                error_payload = cast(
                    dict[str, JsonValue],
                    _default_error_envelope().model_dump(mode="json", exclude_none=True),
                )
            yield _dump_sse(error_payload)
            yield "data: [DONE]\n\n"
            return
        if event_type in ("response.completed", "response.incomplete"):
            for tool_state in state.tool_calls:
                stream_delta = tool_state.build_stream_delta()
                if stream_delta is None:
                    continue
                state.saw_tool_call = True
                role = None
                if not state.sent_role:
                    role = "assistant"
                chunk = ChatCompletionChunk(
                    id="chatcmpl_temp",
                    created=created,
                    model=model,
                    choices=[
                        ChatChunkChoice(
                            index=0,
                            delta=ChatChunkDelta(
                                role=role,
                                tool_calls=[stream_delta.to_chunk_call()],
                            ),
                            finish_reason=None,
                        )
                    ],
                )
                yield _dump_chunk(chunk, include_usage=include_usage)
                if role is not None:
                    state.sent_role = True
            usage = None
            if include_usage:
                response = payload.get("response")
                if isinstance(response, dict):
                    usage = _map_usage(_parse_usage(response.get("usage")))
            finish_reason = "tool_calls" if state.saw_tool_call else "stop"
            if event_type == "response.incomplete" and not state.saw_tool_call:
                finish_reason = _finish_reason_from_incomplete(payload.get("response"))
            done = ChatCompletionChunk(
                id="chatcmpl_temp",
                created=created,
                model=model,
                choices=[
                    ChatChunkChoice(
                        index=0,
                        delta=ChatChunkDelta(),
                        finish_reason=finish_reason,
                    )
                ],
            )
            yield _dump_chunk(done, include_usage=include_usage)
            if include_usage:
                usage_chunk = ChatCompletionChunk(
                    id="chatcmpl_temp",
                    created=created,
                    model=model,
                    choices=[],
                    usage=usage,
                )
                yield _dump_chunk(usage_chunk, include_usage=include_usage)
            yield "data: [DONE]\n\n"
            return


async def stream_chat_chunks(
    stream: AsyncIterator[str],
    model: str,
    *,
    include_usage: bool = False,
) -> AsyncIterator[str]:
    created = int(time.time())
    state = _ChatChunkState()
    terminal_chunk_sent = False
    async for line in stream:
        if terminal_chunk_sent:
            continue
        for chunk in iter_chat_chunks(
            [line],
            model=model,
            created=created,
            state=state,
            include_usage=include_usage,
        ):
            yield chunk
            if chunk.strip() == "data: [DONE]":
                terminal_chunk_sent = True
                break
    if not terminal_chunk_sent:
        yield _dump_sse(_upstream_stream_truncated_error_payload())
        yield "data: [DONE]\n\n"


async def collect_chat_completion(stream: AsyncIterator[str], model: str) -> ChatCompletionResult:
    created = int(time.time())
    content_parts: list[str] = []
    refusal_parts: list[str] = []
    response_id: str | None = None
    usage: ResponseUsage | None = None
    incomplete_reason: str | None = None
    tool_index = ToolCallIndex()
    tool_calls: list[ToolCallState] = []
    terminal_error: ChatCompletionResult | None = None
    terminal_event_seen = False

    async for line in stream:
        payload = _parse_data(line)
        if not payload:
            continue
        event_type = classify_event_type(payload)
        if event_type == "response.output_text.delta":
            delta = payload.get("delta")
            if isinstance(delta, str):
                content_parts.append(delta)
        if event_type == "response.refusal.delta":
            delta = payload.get("delta")
            if isinstance(delta, str):
                refusal_parts.append(delta)
        tool_delta = _tool_call_delta_from_payload(payload, tool_index)
        if tool_delta is not None:
            _merge_tool_call_delta(tool_calls, tool_delta)
        if event_type in ("response.failed", "error"):
            if terminal_error is not None:
                continue
            error = None
            if event_type == "response.failed":
                response = payload.get("response")
                if isinstance(response, dict):
                    maybe_error = response.get("error")
                    if isinstance(maybe_error, dict):
                        error = maybe_error
            else:
                maybe_error = payload.get("error")
                if isinstance(maybe_error, dict):
                    error = maybe_error
            if error is None:
                terminal_error = _default_error_envelope()
            else:
                error_mapping = cast(Mapping[str, JsonValue], error)
                parsed_error = _parse_error_mapping(error_mapping)
                if parsed_error is not None and is_previous_response_not_found_public_shape(
                    code=parsed_error.code,
                    param=parsed_error.param_state,
                    message=parsed_error.message,
                ):
                    terminal_error = OpenAIErrorEnvelope(
                        error=OpenAIError.model_validate(previous_response_stream_incomplete_error()["error"])
                    )
                else:
                    terminal_error = _error_envelope_from_payload(error_mapping)
            continue
        if terminal_error is not None:
            continue
        if event_type in ("response.completed", "response.incomplete"):
            terminal_event_seen = True
            response = payload.get("response")
            if isinstance(response, dict):
                response_id_value = response.get("id")
                if isinstance(response_id_value, str):
                    response_id = response_id_value
                usage = _parse_usage(response.get("usage"))
                if event_type == "response.incomplete":
                    incomplete_reason = _finish_reason_from_incomplete(response)

    if terminal_error is not None:
        return terminal_error
    if not terminal_event_seen:
        return _upstream_stream_truncated_error()

    message_content: str | None = "".join(content_parts)
    message_refusal = "".join(refusal_parts) or None
    message_tool_calls = _compact_tool_calls(tool_calls)
    has_tool_calls = bool(message_tool_calls)
    finish_reason = "tool_calls" if has_tool_calls else (incomplete_reason or "stop")
    if (has_tool_calls or message_refusal) and not message_content:
        message_content = None
    message = ChatCompletionMessage(
        role="assistant",
        content=message_content,
        refusal=message_refusal,
        tool_calls=message_tool_calls or None,
    )
    choice = ChatCompletionChoice(
        index=0,
        message=message,
        finish_reason=finish_reason,
    )
    completion = ChatCompletion(
        id=response_id or "chatcmpl_temp",
        created=created,
        model=model,
        choices=[choice],
        usage=_map_usage(usage),
    )
    return completion


def _map_usage(usage: ResponseUsage | None) -> ChatCompletionUsage | None:
    if usage is None:
        return None
    prompt_tokens = usage.input_tokens
    completion_tokens = usage.output_tokens
    total_tokens = usage.total_tokens
    if prompt_tokens is None and completion_tokens is None and total_tokens is None:
        return None
    prompt_details = None
    cached_tokens = usage.input_tokens_details.cached_tokens if usage.input_tokens_details else None
    if cached_tokens is not None:
        prompt_details = ChatPromptTokensDetails(cached_tokens=cached_tokens)

    completion_details = None
    reasoning_tokens = usage.output_tokens_details.reasoning_tokens if usage.output_tokens_details else None
    if reasoning_tokens is not None:
        completion_details = ChatCompletionTokensDetails(reasoning_tokens=reasoning_tokens)
    return ChatCompletionUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        prompt_tokens_details=prompt_details,
        completion_tokens_details=completion_details,
    )


def _parse_usage(value: JsonValue) -> ResponseUsage | None:
    if not isinstance(value, dict):
        return None
    try:
        return ResponseUsage.model_validate(value)
    except ValidationError:
        return None


def _dump_chunk(chunk: ChatCompletionChunk, *, include_usage: bool = False) -> str:
    payload = chunk.model_dump(mode="json", exclude_none=True)
    if include_usage and "usage" not in payload:
        payload["usage"] = None
    return _dump_sse(payload)


def _dump_sse(payload: Mapping[str, JsonValue]) -> str:
    return format_sse_data(payload)


def _upstream_stream_truncated_error_payload() -> dict[str, JsonValue]:
    return {
        "error": {
            "message": "Responses stream ended before a terminal event",
            "type": "server_error",
            "code": "upstream_stream_truncated",
        }
    }


def _upstream_stream_truncated_error() -> OpenAIErrorEnvelope:
    return OpenAIErrorEnvelope.model_validate(_upstream_stream_truncated_error_payload())


def _finish_reason_from_incomplete(response: JsonValue | None) -> str:
    response_mapping = _as_mapping(response)
    if response_mapping is None:
        return "stop"
    details = _as_mapping(response_mapping.get("incomplete_details"))
    if details is not None:
        reason = details.get("reason")
        if reason in ("max_output_tokens", "max_tokens"):
            return "length"
        if reason == "content_filter":
            return "content_filter"
    return "stop"


def _default_error_envelope() -> OpenAIErrorEnvelope:
    return OpenAIErrorEnvelope(
        error=OpenAIError(
            message="Upstream error",
            type="server_error",
            code="upstream_error",
        )
    )


def _error_envelope_from_payload(payload: Mapping[str, JsonValue]) -> OpenAIErrorEnvelope:
    error = _parse_error_mapping(sanitize_public_error_detail(payload))
    if error is None:
        return _default_error_envelope()
    return OpenAIErrorEnvelope(error=error)


def _parse_error_mapping(payload: Mapping[str, JsonValue]) -> OpenAIError | None:
    """Parse an upstream error while retaining explicit ``param`` presence."""

    normalized = _normalize_error_payload(payload)
    if not normalized and "param" not in payload:
        return None
    param_state = OpenAIErrorParam.from_mapping(payload)
    try:
        error = OpenAIError.model_validate(normalized)
    except ValidationError:
        message = payload.get("message")
        error_type = payload.get("type")
        code = payload.get("code")
        param = payload.get("param")
        plan_type = payload.get("plan_type")
        error = OpenAIError(
            message=message if isinstance(message, str) else None,
            type=error_type if isinstance(error_type, str) else None,
            code=code if isinstance(code, str) else None,
            param=param if isinstance(param, str) else None,
            plan_type=plan_type if isinstance(plan_type, str) else None,
            resets_at=_coerce_number(payload.get("resets_at")),
            resets_in_seconds=_coerce_number(payload.get("resets_in_seconds")),
        )
    error.set_param_state(param_state)
    return error


def _normalize_error_payload(payload: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    normalized: dict[str, JsonValue] = {}
    for key in ("message", "type", "code", "param", "plan_type"):
        value = payload.get(key)
        if isinstance(value, str):
            normalized[key] = value
    for key in ("resets_at", "resets_in_seconds"):
        value = payload.get(key)
        number = _coerce_number(value)
        if number is not None:
            normalized[key] = number
    return normalized


def _coerce_number(value: JsonValue) -> int | float | None:
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _resolve_output_index(payload: Mapping[str, JsonValue]) -> int | None:
    """Extract output_index from a Responses API event payload."""
    val = payload.get("output_index")
    if isinstance(val, int):
        return val
    return None


def _register_item_id_alias(payload: Mapping[str, JsonValue], index: int, indexer: ToolCallIndex) -> None:
    """Register item.id from output_item events as an index alias.

    The Responses API emits output_item.added/done events with item.id
    (e.g. "fc_01ee...") and item.call_id (e.g. "call_kI8y...").
    Subsequent function_call_arguments.delta/done events reference the
    tool call via item_id (= item.id), not call_id.  By registering
    item.id as an alias when we first see the output_item event, later
    delta/done events can resolve to the correct index.
    """
    item = payload.get("item")
    if not isinstance(item, dict):
        return
    item_id = item.get("id")
    call_id = item.get("call_id")
    if isinstance(item_id, str) and item_id:
        if item_id != call_id:
            indexer.register_alias(item_id, index)

    output_index = _resolve_output_index(payload)
    if output_index is not None:
        indexer.register_output_index(output_index, index)


def _tool_call_delta_from_payload(payload: Mapping[str, JsonValue], indexer: ToolCallIndex) -> ToolCallDelta | None:
    if not _is_tool_call_event(payload):
        return None
    identity = _ToolEventIdentity.from_payload(payload)
    fields = _extract_tool_call_fields(payload, identity)
    if fields is None:
        return None
    routing_id = identity.compat_call or _first_str(*identity.item_aliases)
    return _index_tool_call_delta(payload, indexer, fields, _resolve_output_index(payload), routing_id)


def _index_tool_call_delta(
    payload: Mapping[str, JsonValue],
    indexer: ToolCallIndex,
    fields: tuple[str | None, str | None, str | None, str | None],
    output_index: int | None,
    routing_id: str | None,
) -> ToolCallDelta:
    call_id, name, arguments, tool_type = fields
    index = indexer.index_for_output_index(output_index, routing_id, name)
    _register_item_id_alias(payload, index, indexer)
    return ToolCallDelta(
        index=index,
        call_id=call_id,
        name=name,
        arguments=arguments,
        tool_type=tool_type,
        arguments_mode=_tool_call_arguments_mode(payload),
    )


def _is_tool_call_event(payload: Mapping[str, JsonValue]) -> bool:
    event_type = payload.get("type")
    if isinstance(event_type, str) and ("tool_call" in event_type or "function_call" in event_type):
        return True
    item = _as_mapping(payload.get("item"))
    if item is not None:
        item_type = item.get("type")
        if isinstance(item_type, str) and ("tool" in item_type or "function" in item_type):
            return True
        if any(key in item for key in ("call_id", "tool_call_id", "arguments", "function", "name")):
            return True
    if any(key in payload for key in ("call_id", "tool_call_id")):
        return True
    if "arguments" in payload and ("name" in payload or "function" in payload):
        return True
    return False


def _extract_tool_call_fields(
    payload: Mapping[str, JsonValue],
    identity: _ToolEventIdentity,
) -> tuple[str | None, str | None, str | None, str | None] | None:
    candidate = _select_tool_call_candidate(payload)
    delta = candidate.get("delta")
    delta_map = _as_mapping(delta)
    delta_text = delta if isinstance(delta, str) else None

    arguments = None
    candidate_arguments = candidate.get("arguments")
    if isinstance(candidate_arguments, str):
        arguments = candidate_arguments
    if arguments is None and isinstance(delta_text, str):
        arguments = delta_text
    if arguments is None and delta_map is not None:
        delta_arguments = delta_map.get("arguments")
        if isinstance(delta_arguments, str):
            arguments = delta_arguments
        else:
            function = _as_mapping(delta_map.get("function"))
            if function is not None:
                function_arguments = function.get("arguments")
                if isinstance(function_arguments, str):
                    arguments = function_arguments

    if identity.compat_call is None and identity.compat_name is None and arguments is None:
        return None
    return identity.compat_call, identity.compat_name, arguments, identity.compat_kind


def _select_tool_call_candidate(payload: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
    item = _as_mapping(payload.get("item"))
    if item is not None:
        item_type = item.get("type")
        if isinstance(item_type, str) and ("tool" in item_type or "function" in item_type):
            return item
        if any(key in item for key in ("call_id", "tool_call_id", "arguments", "function", "name")):
            return item
    return payload


def _tool_call_key(call_id: str | None, name: str | None) -> str | None:
    if call_id:
        return f"id:{call_id}"
    if name:
        return f"name:{name}"
    return None


def _tool_call_arguments_mode(payload: Mapping[str, JsonValue]) -> Literal["append", "replace"]:
    event_type = payload.get("type")
    if isinstance(event_type, str):
        if event_type.endswith(".delta"):
            return "append"
        if event_type.endswith(".done"):
            return "replace"
        if event_type == "response.output_item.added":
            return "replace"
    return "replace"


def _as_mapping(value: JsonValue) -> Mapping[str, JsonValue] | None:
    if is_json_mapping(value):
        return value
    return None


def _first_str(*values: JsonValue) -> str | None:
    for value in values:
        if isinstance(value, str) and value:
            return value
    return None


def _merge_tool_call_delta(tool_calls: list[ToolCallState], delta: ToolCallDelta) -> ToolCallState:
    while len(tool_calls) <= delta.index:
        tool_calls.append(ToolCallState(index=len(tool_calls)))
    tool_calls[delta.index].apply_delta(delta)
    return tool_calls[delta.index]


def _compact_tool_calls(tool_calls: list[ToolCallState]) -> list[ChatMessageToolCall]:
    cleaned: list[ChatMessageToolCall] = []
    for call in tool_calls:
        tool_call = call.to_message_tool_call()
        if tool_call is not None:
            cleaned.append(tool_call)
    return cleaned


def _pending_stream_value(emitted: str | None, current: str | None) -> str | None:
    if current is None:
        return None
    if emitted is None or emitted != current:
        return current
    return None


def _pending_stream_arguments(emitted: str, current: str) -> str | None:
    if not current or current == emitted:
        return None
    if not emitted:
        return current
    if current.startswith(emitted):
        suffix = current[len(emitted) :]
        return suffix or None
