"""Pure helpers for building a complete HTTP bridge transcript.

Identity, echo comparison, tool-item de-duplication, and the spool
materializer stay side-effect free so the gated capture release and the
later recovery release can share the same rules without changing the
request path beyond the explicitly flagged capture writer.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import cast

from app.core.openai.parsing import classify_event_type
from app.core.types import JsonValue
from app.core.utils.sse import extract_sse_data, parse_sse_data_json

_TOOL_CALL_TYPES = frozenset({"function_call", "custom_tool_call", "apply_patch_call"})
_TOOL_OUTPUT_TYPES = frozenset({"function_call_output", "custom_tool_call_output", "apply_patch_call_output"})
_TOOL_ITEM_TYPES = _TOOL_CALL_TYPES | _TOOL_OUTPUT_TYPES


def output_item_identity(item: Mapping[str, JsonValue]) -> dict[str, str]:
    """Return the stable identity fields present on an output item.

    ``id`` identifies the provider-owned output item, while ``call_id`` pairs
    tool calls with their outputs.  ``type`` is included as the discriminator;
    values with another shape are intentionally ignored so callers can fail
    closed through :func:`output_item_identity_is_valid`.
    """

    identity: dict[str, str] = {}
    for field in ("id", "call_id", "type"):
        value = item.get(field)
        if isinstance(value, str) and value:
            identity[field] = value
    return identity


def output_item_identity_is_valid(identity: Mapping[str, str]) -> bool:
    """Validate the identity required for a Responses output-item lifecycle."""

    item_type = identity.get("type")
    if not isinstance(item_type, str) or not item_type:
        return False
    if item_type in _TOOL_CALL_TYPES:
        return bool(identity.get("id")) and bool(identity.get("call_id"))
    if item_type in _TOOL_OUTPUT_TYPES:
        return bool(identity.get("call_id"))
    # A persisted non-tool output is replayable only when it can be matched to
    # the same provider item on a subsequent echo.  ``compaction`` is the one
    # intentional identity-less envelope: it represents a boundary marker,
    # not a repeatable output item.
    if item_type == "compaction":
        return True
    return bool(identity.get("id"))


def output_item_identities_match(expected: Mapping[str, str], actual: Mapping[str, str]) -> bool:
    """Require every identity field observed in ``expected`` on ``actual``."""

    return all(actual.get(field) == value for field, value in expected.items())


def _without_response_owned_id(item: JsonValue) -> JsonValue:
    if not isinstance(item, dict):
        return item
    copied = dict(item)
    copied.pop("id", None)
    return copied


def _canonical_item(item: JsonValue, *, omit_status: bool = False) -> str:
    normalized = _without_response_owned_id(item)
    if isinstance(normalized, dict):
        normalized = dict(normalized)
        if omit_status:
            normalized.pop("status", None)
    return json.dumps(normalized, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def items_match_for_echo(left: JsonValue, right: JsonValue) -> bool:
    """Compare two echoed items while allowing an omitted status or provider id.

    Providers may omit the optional ``status`` when echoing a completed item,
    but two explicit and different statuses describe divergent execution
    state and must not be treated as the same item.
    """

    if isinstance(left, dict) and isinstance(right, dict):
        left_status = left.get("status")
        right_status = right.get("status")
        if "status" in left and "status" in right and left_status != right_status:
            return False
    return _canonical_item(left, omit_status=True) == _canonical_item(right, omit_status=True)


def deduplicate_exact_replayed_tool_items(items: Iterable[JsonValue]) -> list[JsonValue] | None:
    """Remove exact repeated tool call/output echoes without masking conflicts.

    A replay request can echo a tool item already retained in the durable
    transcript.  Repeated items with the same ``call_id`` are dropped only
    when their canonical content agrees exactly.  A second item with the same
    call id but different type or content is ambiguous and returns ``None`` so
    a caller can fail closed.  Non-tool items and malformed tool entries are
    preserved for the caller's normal validation.
    """

    materialized = list(items)
    seen_calls: dict[str, tuple[str, str, bool]] = {}
    seen_outputs: dict[str, tuple[str, str, bool]] = {}
    drop: set[int] = set()

    for index, item in enumerate(materialized):
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if not isinstance(item_type, str):
            # Preserve malformed entries for the caller's normal validation;
            # checking membership on an array/object would raise TypeError.
            continue
        if item_type not in _TOOL_ITEM_TYPES:
            continue
        call_id = item.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            continue

        is_malformed_call = item_type in _TOOL_CALL_TYPES and (
            not isinstance(item.get("id"), str) or not item.get("id")
        )
        canonical = _canonical_item(cast(JsonValue, item))
        seen = seen_calls if item_type in _TOOL_CALL_TYPES else seen_outputs
        previous = seen.get(call_id)
        if previous is None:
            seen[call_id] = (item_type, canonical, not is_malformed_call)
            continue
        previous_type, previous_canonical, has_valid_previous = previous
        if previous_type != item_type or previous_canonical != canonical:
            return None
        if not is_malformed_call and has_valid_previous:
            drop.add(index)
        elif not is_malformed_call:
            seen[call_id] = (item_type, canonical, True)

    return [item for index, item in enumerate(materialized) if index not in drop]


def terminal_output_is_valid(response: JsonValue) -> bool:
    """Validate the ``response`` object of a terminal completion payload.

    A terminal event without an ``output`` key is treated as empty rather
    than invalid; a present ``output`` must be a list of objects.  Anything
    else makes the operation ineligible for complete-transcript capture.
    """

    if not isinstance(response, dict):
        return False
    if "output" not in response:
        return True
    output = response["output"]
    return isinstance(output, list) and all(
        isinstance(item, dict) and output_item_identity_is_valid(output_item_identity(item)) for item in output
    )


def materialize_output_items_from_events(events: Iterable[str]) -> list[JsonValue] | None:
    """Recover terminal output items from the durable SSE event spool.

    Codex commonly sends the complete response with an empty
    ``response.completed.response.output`` and carries the actual assistant
    or tool items in the preceding ``response.output_item.done`` events.
    Those events are the canonical replay material; treating the empty
    terminal array as authoritative silently produces an unusable
    transcript.

    The materializer is deliberately fail-closed: malformed items, duplicate
    output indexes, an unfinished added item, or a missing terminal event
    make the operation ineligible for complete-transcript capture.
    """

    completed_output: list[JsonValue] | None = None
    output_items: dict[int, JsonValue] = {}
    added_indexes: set[int] = set()
    added_identities: dict[int, dict[str, str]] = {}
    done_indexes: set[int] = set()
    saw_completed = False

    for event_text in events:
        # Comment/keepalive blocks and the SSE ``[DONE]`` sentinel carry no
        # materializable JSON and are safe to ignore.  Once a data payload
        # is present, however, a parse failure or non-object value makes the
        # transcript incomplete rather than silently dropping an event.
        if extract_sse_data(event_text) is None:
            continue
        payload = parse_sse_data_json(event_text)
        if not isinstance(payload, dict):
            return None
        event_type = classify_event_type(payload)
        if event_type in {"response.output_item.added", "response.output_item.done"}:
            if saw_completed:
                # Output lifecycle frames after the terminal response belong
                # to a different/corrupt stream and must not be replayed.
                return None
            output_index = payload.get("output_index")
            item = payload.get("item")
            if type(output_index) is not int or output_index < 0 or not isinstance(item, dict):
                return None
            if event_type == "response.output_item.added":
                if output_index in added_indexes or output_index in done_indexes:
                    return None
                identity = output_item_identity(item)
                if not output_item_identity_is_valid(identity):
                    return None
                added_indexes.add(output_index)
                added_identities[output_index] = identity
                continue
            if output_index in done_indexes:
                return None
            done_identity = output_item_identity(item)
            if not output_item_identity_is_valid(done_identity):
                return None
            if output_index in added_identities and not output_item_identities_match(
                added_identities[output_index], done_identity
            ):
                return None
            existing = output_items.get(output_index)
            if existing is not None and _canonical_item(existing) != _canonical_item(item):
                return None
            output_items[output_index] = cast(JsonValue, item)
            done_indexes.add(output_index)
            continue
        if event_type in {"response.incomplete", "response.failed", "error", "response.cancelled"}:
            return None
        if event_type != "response.completed":
            continue
        if saw_completed:
            # A durable response stream has exactly one terminal completion.
            # Accepting a later completion would silently replace the first
            # snapshot and let recovery replay a different transcript than
            # the one the client observed.
            return None
        saw_completed = True
        response = payload.get("response")
        if not terminal_output_is_valid(response):
            return None
        output = response.get("output") if isinstance(response, dict) else None
        if output is not None:
            completed_output = cast(list[JsonValue], output)

    if not saw_completed or added_indexes - done_indexes:
        return None
    if output_items:
        output_indexes = sorted(output_items)
        if output_indexes != list(range(len(output_indexes))):
            return None
        materialized_output = [output_items[index] for index in output_indexes]
        # A non-empty terminal output is an independent representation of
        # the same response.  The durable spool is only replayable when both
        # representations agree; otherwise choosing the indexed events would
        # silently discard a conflicting terminal payload.
        if completed_output is not None and completed_output and (len(completed_output) != len(materialized_output)):
            return None
        if completed_output is not None and completed_output:
            for terminal_item, indexed_item in zip(completed_output, materialized_output):
                terminal_identity = output_item_identity(terminal_item) if isinstance(terminal_item, dict) else {}
                if not isinstance(indexed_item, dict):
                    return None
                indexed_identity = output_item_identity(indexed_item)
                # Replay validation must retain lifecycle identity checks even
                # though the payload comparison tolerates an omitted status
                # field in terminal echoes.
                if not output_item_identities_match(indexed_identity, terminal_identity):
                    return None
                if not output_item_identities_match(terminal_identity, indexed_identity):
                    return None
                if not items_match_for_echo(terminal_item, indexed_item):
                    return None
        return materialized_output
    return completed_output
