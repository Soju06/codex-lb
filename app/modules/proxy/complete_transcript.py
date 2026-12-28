"""Pure helpers for building a complete HTTP bridge transcript.

Identity, echo comparison, tool-item de-duplication, and the spool
materializer stay side-effect free so the gated capture release and the
gated recovery reader can share the same rules without changing the
request path beyond the explicitly flagged capture writer.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import cast

from app.core.openai.parsing import classify_event_type
from app.core.types import JsonValue
from app.core.utils.sse import extract_sse_data, parse_sse_data_json
from app.modules.proxy.durable_bridge_repository import DurableBridgeTranscriptTurn
from app.modules.proxy.replay_safety import (
    responses_input_items_are_self_contained_fresh_replay,
    responses_payload_is_account_neutral_fresh_replay,
)

_TOOL_CALL_TYPES = frozenset({"function_call", "custom_tool_call", "apply_patch_call"})
_TOOL_OUTPUT_TYPES = frozenset({"function_call_output", "custom_tool_call_output", "apply_patch_call_output"})
_TOOL_ITEM_TYPES = _TOOL_CALL_TYPES | _TOOL_OUTPUT_TYPES
# Input items that open a counted conversational turn boundary for
# ``derive_replay_input_turn_count``. A user message is a boundary; a settled
# tool output is a subsequent turn even when the client keeps the original user
# message in the same root body. Assistant messages are not boundaries, so an
# assistant message that is not preceded by such a boundary fails closed.
_COUNTED_BOUNDARY_ITEM_TYPES = _TOOL_OUTPUT_TYPES
_OMIT_OUTPUT_TYPES = frozenset({"reasoning", "tool_search_call", "tool_search_output", "web_search_call"})
_LEGACY_TURN_METADATA_FIELDS = frozenset({"turn_id"})
_LEGACY_INTERNAL_METADATA_FIELDS = frozenset({"create_time", "turn_id"})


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


def build_complete_replay_payload(
    turns: Iterable[DurableBridgeTranscriptTurn],
    *,
    continuation_request_text: str | None = None,
    allow_unanchored_continuation: bool = False,
    max_input_items: int = 4096,
    max_bytes: int = 8 * 1024 * 1024,
) -> str | None:
    """Build an unanchored response.create body from a completed turn chain.

    Each durable turn stores the request body sent for that turn and the
    terminal response output.  The client normally sends only the delta after
    ``previous_response_id``; this function inserts the preceding response
    output before each delta and removes the stale anchor.  Ambiguous shapes,
    unsupported output items, or oversized transcripts fail closed.
    """

    materialized = list(turns)
    if not materialized:
        return None

    canonical_input: list[JsonValue] = []
    client_input_history: list[JsonValue] = []
    latest_payload: dict[str, JsonValue] | None = None
    for index, turn in enumerate(materialized):
        try:
            parsed = json.loads(turn.operation.request_text or "")
            _output_items = json.loads(turn.response_output_items_json)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(parsed, dict) or not isinstance(_output_items, list):
            return None
        if index > 0 and not isinstance(parsed.get("previous_response_id"), str):
            # A missing parent on a non-root turn means the stored chain and
            # request body disagree; do not guess how to join it.
            return None
        latest_payload = dict(parsed)
        _drop_bridge_operation_metadata(latest_payload)
        latest_payload.pop("previous_response_id", None)
        latest_payload.pop("stream", None)
        latest_payload["type"] = "response.create"

        turn_input = _normalize_input(parsed.get("input"))
        if turn_input is None:
            return None
        turn_input = _sanitize_replay_items(turn_input)
        if not _items_are_json_values(turn_input):
            return None

        # Full-history clients may resend the already persisted input prefix.
        # Accept that only when the prefix matches byte-for-byte after IDs are
        # removed; otherwise this is a delta and is appended as-is.
        fresh_input = turn_input
        prior_turn_includes_output = bool(
            index > 0 and getattr(materialized[index - 1], "replay_input_includes_response_output", False)
        )
        include_prior_output = index > 0 and not prior_turn_includes_output
        prior_output = _sanitize_output_items(materialized[index - 1].response_output_items_json) if index > 0 else []
        if index > 0 and prior_output is None:
            return None
        canonical_with_prior = canonical_input + (prior_output or []) if include_prior_output else canonical_input
        if (
            parsed.get("previous_response_id") in (None, "")
            and canonical_with_prior
            and (matched_input := _strip_omitted_output_prefix(turn_input, canonical_with_prior)) is not None
        ):
            fresh_input = matched_input
            # The matched prefix already contains ``prior_output``; retain it
            # in the canonical transcript so a full-history resend cannot drop
            # the preceding assistant or tool output.
            canonical_input = list(canonical_with_prior)
            include_prior_output = False
        elif (
            parsed.get("previous_response_id") in (None, "")
            and index > 0
            and prior_output
            and (matched_input := _strip_omitted_output_prefix(turn_input, prior_output)) is not None
        ):
            # Responses clients may send the immediately preceding output as
            # the first part of a delta (for example a function_call followed
            # by its function_call_output).  It is already inserted below;
            # strip the echoed prefix so tool call IDs are not duplicated.
            fresh_input = matched_input
        elif (
            parsed.get("previous_response_id") in (None, "")
            and index > 0
            and prior_output
            and (matched_input := _strip_omitted_output_subsequence(turn_input, prior_output)) is not None
        ):
            # Some clients place a short fresh prefix before echoing the
            # immediately preceding response. Remove only that exact echoed
            # subsequence so the stored output is inserted once below.
            fresh_input = matched_input
        elif (
            parsed.get("previous_response_id") in (None, "")
            and client_input_history
            and _items_prefix_matches(turn_input, client_input_history)
        ):
            fresh_input = turn_input[len(client_input_history) :]
        elif (
            parsed.get("previous_response_id") in (None, "")
            and client_input_history
            and _items_prefix_matches(client_input_history, turn_input)
        ):
            # A shorter resend cannot prove which historical items were
            # intentionally omitted, so it is not a complete transcript.
            return None

        if include_prior_output:
            assert prior_output is not None
            canonical_input.extend(prior_output)
        canonical_input.extend(fresh_input)
        client_input_history.extend(fresh_input)
        if len(canonical_input) > max_input_items:
            return None

    if continuation_request_text is not None:
        try:
            continuation_payload = json.loads(continuation_request_text)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(continuation_payload, dict):
            return None
        continuation_previous_response_id = continuation_payload.get("previous_response_id")
        if (
            materialized[-1].operation.response_id is not None
            and continuation_previous_response_id != materialized[-1].operation.response_id
            and not (allow_unanchored_continuation and continuation_previous_response_id in (None, ""))
        ):
            return None
        continuation_input = _normalize_input(continuation_payload.get("input"))
        if continuation_input is None:
            return None
        continuation_input = _sanitize_replay_items(continuation_input)
        latest_prior_output = _sanitize_output_items(materialized[-1].response_output_items_json)
        if latest_prior_output is None:
            return None
        replay_input_includes_latest_output = bool(
            getattr(materialized[-1], "replay_input_includes_response_output", False)
        )
        # Synthetic snapshot roots already contain their terminal output in
        # ``canonical_input``.  A continuation may send only the new tool
        # output (without echoing the preceding function call), so default to
        # not appending that output a second time.  Ordinary turns retain the
        # historical behavior and insert their stored output once.
        include_prior_output = not replay_input_includes_latest_output
        canonical_with_latest_output = (
            canonical_input if replay_input_includes_latest_output else canonical_input + latest_prior_output
        )
        if (
            continuation_previous_response_id in (None, "")
            and canonical_with_latest_output
            and (matched_input := _strip_omitted_output_prefix(continuation_input, canonical_with_latest_output))
            is not None
        ):
            # The matched prefix includes the latest persisted response
            # output. Keep it in the canonical transcript while retaining only
            # the new suffix from the full-history continuation.
            canonical_input = list(canonical_with_latest_output)
            continuation_input = matched_input
            include_prior_output = False
        elif (
            allow_unanchored_continuation
            and continuation_previous_response_id in (None, "")
            and _items_prefix_matches(continuation_input, canonical_input)
        ):
            # A compacted unanchored request may omit the latest response
            # output. Keep only its new suffix and insert that output below;
            # the full-output branch above has already handled complete echoes.
            continuation_input = continuation_input[len(canonical_input) :]
            include_prior_output = not replay_input_includes_latest_output
        elif (
            continuation_previous_response_id in (None, "")
            and latest_prior_output
            and (matched_input := _strip_omitted_output_prefix(continuation_input, latest_prior_output)) is not None
        ):
            # A delta may echo only the immediately preceding output rather
            # than the full canonical history.  Strip that output; synthetic
            # snapshot roots already contain it, while ordinary turns need it
            # inserted once below.
            continuation_input = matched_input
            include_prior_output = not replay_input_includes_latest_output
        elif (
            not allow_unanchored_continuation
            and continuation_previous_response_id in (None, "")
            and latest_prior_output
            and (matched_input := _strip_omitted_output_subsequence(continuation_input, latest_prior_output))
            is not None
        ):
            # A continuation may echo the prior response after a short
            # developer/user prefix rather than at index zero. An unanchored
            # continuation cannot prove that short prefix is a faithful
            # compaction rather than a divergence, so this ambiguous echo
            # strip stays anchored-only and unanchored roots fail closed below.
            continuation_input = matched_input
            include_prior_output = not replay_input_includes_latest_output
        elif (
            continuation_previous_response_id in (None, "")
            and client_input_history
            and _items_prefix_matches(continuation_input, client_input_history)
        ):
            continuation_input = continuation_input[len(client_input_history) :]
        elif (
            continuation_previous_response_id in (None, "")
            and client_input_history
            and _items_prefix_matches(client_input_history, continuation_input)
        ):
            return None
        elif allow_unanchored_continuation and continuation_previous_response_id in (None, ""):
            # An unanchored continuation must prove how its input relates to
            # the durable prefix. If the client compacted or otherwise
            # diverged from that prefix, concatenating both histories would
            # silently duplicate or contradict context. Fail closed rather
            # than dispatching an unproven replay.
            return None
        prior_output = latest_prior_output if include_prior_output else []
        if prior_output is None:
            return None
        latest_payload = dict(continuation_payload)
        _drop_bridge_operation_metadata(latest_payload)
        latest_payload.pop("previous_response_id", None)
        latest_payload.pop("stream", None)
        latest_payload["type"] = "response.create"
        latest_payload["input"] = canonical_input + prior_output + continuation_input
        canonical_input = list(latest_payload["input"])
        if len(canonical_input) > max_input_items:
            return None

    if latest_payload is None or not canonical_input:
        return None
    deduplicated_input = deduplicate_exact_replayed_tool_items(canonical_input)
    if deduplicated_input is None:
        return None
    canonical_input = deduplicated_input
    if not responses_input_items_are_self_contained_fresh_replay(canonical_input):
        return None
    latest_payload["input"] = canonical_input
    validation_payload = dict(latest_payload)
    # ``type`` is a transport discriminator, not part of the Responses
    # request payload accepted by the account-neutral replay validator.
    validation_payload.pop("type", None)
    if not responses_payload_is_account_neutral_fresh_replay(validation_payload):
        return None
    latest_payload_bytes = json.dumps(latest_payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    if len(latest_payload_bytes) > max_bytes:
        return None
    return latest_payload_bytes.decode("utf-8")


def build_replay_input_snapshot(
    turns: Iterable[DurableBridgeTranscriptTurn],
    *,
    request_text: str,
    response_output_items_json: str,
    max_input_items: int = 4096,
    max_bytes: int = 8 * 1024 * 1024,
) -> str | None:
    """Build a bounded, self-contained input snapshot for a completed turn.

    The snapshot contains the complete replay input *including* the current
    turn's sanitized output.  It is intentionally stored independently from
    ``previous_response_id`` so it can survive upstream response retention
    and let a later continuation start from a fresh response.create body.
    """

    materialized_turns = list(turns)
    if materialized_turns:
        replay_text = build_complete_replay_payload(
            materialized_turns,
            continuation_request_text=request_text,
            max_input_items=max_input_items,
            max_bytes=max_bytes,
        )
    else:
        try:
            parsed = json.loads(request_text)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(parsed, dict):
            return None
        input_items = _normalize_input(parsed.get("input"))
        if input_items is None:
            return None
        input_items = _sanitize_replay_items(input_items)
        if not _items_are_json_values(input_items):
            return None
        fresh_payload = dict(parsed)
        _drop_bridge_operation_metadata(fresh_payload)
        fresh_payload.pop("previous_response_id", None)
        fresh_payload.pop("stream", None)
        fresh_payload["type"] = "response.create"
        fresh_payload["input"] = input_items
        replay_text = json.dumps(fresh_payload, ensure_ascii=True, separators=(",", ":"))
        if len(replay_text.encode("utf-8")) > max_bytes:
            return None

    if not replay_text:
        return None
    try:
        replay_payload = json.loads(replay_text)
        output_items = _sanitize_output_items(response_output_items_json)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(replay_payload, dict) or output_items is None:
        return None
    input_items = _normalize_input(replay_payload.get("input"))
    if input_items is None:
        return None
    snapshot_items = input_items + output_items
    if len(snapshot_items) > max_input_items or not _items_are_json_values(snapshot_items):
        return None
    snapshot_text = json.dumps(snapshot_items, ensure_ascii=True, separators=(",", ":"))
    if len(snapshot_text.encode("utf-8")) > max_bytes:
        return None
    return snapshot_text


def build_unanchored_root_replay_payload(
    request_text: str,
    *,
    max_input_items: int = 4096,
    max_bytes: int = 8 * 1024 * 1024,
) -> str | None:
    """Sanitize a client-supplied full-history root for explicit recovery.

    Older sessions can predate the durable operation transcript, leaving no
    completed turns from which :func:`build_complete_replay_payload` can
    reconstruct a chain.  When the client has nevertheless supplied a
    self-contained history, the opt-in recovery path can use that body as the
    replay source.  This helper deliberately accepts only an unanchored,
    account-neutral payload and strips the same response-owned fields as the
    durable transcript builder.
    """

    try:
        payload = json.loads(request_text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("previous_response_id") not in (None, ""):
        return None
    if payload.get("conversation") not in (None, ""):
        return None
    input_items = _normalize_input(payload.get("input"))
    if input_items is None:
        return None
    input_items = _sanitize_replay_items(input_items)
    if not input_items or len(input_items) > max_input_items:
        return None
    if not _items_are_json_values(input_items):
        return None
    if not responses_input_items_are_self_contained_fresh_replay(input_items):
        return None
    replay_payload = dict(payload)
    _drop_bridge_operation_metadata(replay_payload)
    replay_payload.pop("previous_response_id", None)
    replay_payload.pop("stream", None)
    replay_payload["type"] = "response.create"
    replay_payload["input"] = input_items
    validation_payload = dict(replay_payload)
    # ``type`` is a transport discriminator, not part of the Responses
    # request payload accepted by the account-neutral replay validator.
    validation_payload.pop("type", None)
    if not responses_payload_is_account_neutral_fresh_replay(validation_payload):
        return None
    replay_bytes = json.dumps(replay_payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    if len(replay_bytes) > max_bytes:
        return None
    return replay_bytes.decode("utf-8")


def derive_replay_input_turn_count(request_text: str) -> int | None:
    """Derive conversation turns represented by a self-contained root body.

    Ordinary roots represent one user request.  A client may also submit a
    self-contained full history without ``previous_response_id``; count user
    messages as conversational turn boundaries.  Shapes that cannot be
    validated as account-neutral replay remain unknown so callers fail closed
    instead of undercounting arbitrary history.
    """

    try:
        payload = json.loads(request_text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("previous_response_id") not in (None, ""):
        return None
    raw_input = payload.get("input")
    input_items = _normalize_input(raw_input)
    if input_items is None:
        return None
    input_items = _sanitize_replay_items(input_items)
    if not input_items or not _items_are_json_values(input_items):
        return None
    if not responses_input_items_are_self_contained_fresh_replay(input_items):
        return None
    validation_payload = dict(payload)
    validation_payload.pop("type", None)
    _drop_bridge_operation_metadata(validation_payload)
    validation_payload["input"] = input_items
    if not responses_payload_is_account_neutral_fresh_replay(validation_payload):
        return None
    if isinstance(raw_input, str):
        return 1
    # Walk the input once so every assistant message is anchored to a counted
    # conversational boundary. A user message opens a boundary; a settled tool
    # output is a subsequent turn even when the client keeps the original user
    # message in the same root body (the validator above proves each output
    # settles a distinct call, so counting outputs is conservative for parallel
    # tool batches). An assistant message represents model output *within* a
    # turn, so it must directly follow such a boundary. An assistant message
    # that does not (for example a leading assistant, or a run of assistants
    # after a single user message) has no provable turn depth, so the whole
    # root fails closed rather than being admitted under an under-counted
    # depth.
    turn_count = 0
    previous_was_boundary = False
    for item in input_items:
        if not isinstance(item, dict):
            return None
        item_type = item.get("type")
        role = item.get("role")
        is_message = item_type in (None, "message")
        if is_message and role == "user":
            turn_count += 1
            previous_was_boundary = True
            continue
        if item_type in _COUNTED_BOUNDARY_ITEM_TYPES:
            turn_count += 1
            previous_was_boundary = True
            continue
        if is_message and role == "assistant":
            if not previous_was_boundary:
                # An assistant message that does not directly follow a counted
                # user/tool boundary has no provable turn depth; fail closed
                # instead of undercounting arbitrary assistant history.
                return None
            previous_was_boundary = False
            continue
        # Tool calls and other non-boundary items neither open a turn nor need
        # one; leave the boundary state unchanged so a following tool output or
        # user message still anchors correctly.
    if turn_count > 0:
        return turn_count
    # A single validated non-message item can still be the current request;
    # multiple such items do not expose a trustworthy conversational boundary.
    return 1 if len(input_items) == 1 else None


def _normalize_input(value: JsonValue | None) -> list[JsonValue] | None:
    if isinstance(value, list):
        return list(value)
    if isinstance(value, str) and value:
        return [{"type": "message", "role": "user", "content": value}]
    return None


def _drop_bridge_operation_metadata(payload: dict[str, JsonValue]) -> None:
    metadata = payload.get("client_metadata")
    if not isinstance(metadata, dict) or "codex_lb_operation_id" not in metadata:
        return
    cleaned = dict(metadata)
    cleaned.pop("codex_lb_operation_id", None)
    if cleaned:
        payload["client_metadata"] = cleaned
    else:
        payload.pop("client_metadata", None)


def _strip_item_id(item: JsonValue) -> JsonValue:
    if not isinstance(item, dict):
        return item
    stripped = dict(item)
    stripped.pop("id", None)
    return stripped


def _sanitize_replay_items(items: list[JsonValue]) -> list[JsonValue]:
    """Remove only response-owned fields from persisted replay items.

    Older snapshots captured provider bookkeeping that the account-neutral
    validator correctly rejects today.  The exact legacy shapes handled here
    are generated metadata, not user input; unknown fields remain untouched so
    the validator still fails closed for anything ambiguous.
    """

    return [_sanitize_replay_item(item) for item in items if not _is_omitted_output_item(item)]


def _sanitize_replay_item(item: JsonValue) -> JsonValue:
    if not isinstance(item, dict):
        return item
    sanitized = cast(dict[str, JsonValue], _strip_item_id(item))
    metadata = sanitized.get("metadata")
    if (
        isinstance(metadata, dict)
        and set(metadata) == _LEGACY_TURN_METADATA_FIELDS
        and _is_nonblank_string(metadata.get("turn_id"))
    ):
        sanitized.pop("metadata", None)
    internal_metadata = sanitized.get("internal_chat_message_metadata_passthrough")
    if (
        isinstance(internal_metadata, dict)
        and set(internal_metadata) == _LEGACY_INTERNAL_METADATA_FIELDS
        and _is_nonblank_string(internal_metadata.get("turn_id"))
        and isinstance(internal_metadata.get("create_time"), (int, float))
        and not isinstance(internal_metadata.get("create_time"), bool)
    ):
        sanitized["internal_chat_message_metadata_passthrough"] = {
            "turn_id": internal_metadata["turn_id"],
        }
    content = sanitized.get("content")
    if isinstance(content, list):
        sanitized["content"] = [_sanitize_replay_content_part(part) for part in content]
    if sanitized.get("type") in {"function_call_output", "custom_tool_call_output"}:
        output = sanitized.get("output")
        if isinstance(output, list):
            sanitized["output"] = [
                part
                for part in output
                if not (
                    isinstance(part, dict) and part.get("type") in {"input_text", "text"} and part.get("text") == ""
                )
            ]
    return sanitized


def _sanitize_replay_content_part(part: JsonValue) -> JsonValue:
    if not isinstance(part, dict) or part.get("type") != "output_text":
        return part
    sanitized = dict(part)
    # Responses output annotations and logprobs are provider-owned metadata;
    # neither is accepted when the same text is sent back as fresh input.
    sanitized.pop("annotations", None)
    sanitized.pop("logprobs", None)
    return sanitized


def _is_nonblank_string(value: JsonValue | None) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _items_prefix_matches(items: list[JsonValue], prefix: list[JsonValue]) -> bool:
    if len(items) < len(prefix):
        return False
    return all(items_match_for_echo(left, right) for left, right in zip(items, prefix))


def _strip_omitted_output_prefix(items: list[JsonValue], prefix: list[JsonValue]) -> list[JsonValue] | None:
    """Strip a stored output prefix while tolerating omitted output echoes.

    Reasoning and hosted search/tool envelopes are intentionally removed from
    account-neutral replay snapshots. Codex may still echo those items before
    the retained tool call in a continuation request. They are safe to drop,
    but only after every non-omitted item matches the durable prefix.
    """
    item_index = 0
    for expected in prefix:
        while item_index < len(items) and _is_omitted_output_item(items[item_index]):
            item_index += 1
        if item_index >= len(items) or not items_match_for_echo(items[item_index], expected):
            return None
        item_index += 1
    while item_index < len(items) and _is_omitted_output_item(items[item_index]):
        item_index += 1
    return items[item_index:]


def _strip_omitted_output_subsequence(items: list[JsonValue], subsequence: list[JsonValue]) -> list[JsonValue] | None:
    """Remove one exact echoed response sequence after fresh input.

    Prefix-only matching misses clients that send a short new message before
    echoing the immediately preceding assistant/tool output. This helper is
    used only after stricter prefix matching fails and preserves all items
    around the one canonical subsequence it removes.
    """
    if not subsequence or len(items) < len(subsequence):
        return None
    for start in range(len(items) - len(subsequence) + 1):
        if all(items_match_for_echo(items[start + offset], expected) for offset, expected in enumerate(subsequence)):
            return items[:start] + items[start + len(subsequence) :]
    return None


def _is_omitted_output_item(item: JsonValue) -> bool:
    return isinstance(item, dict) and (
        item.get("type") == "reasoning"
        or (item.get("type") in _OMIT_OUTPUT_TYPES and item.get("status") == "completed")
    )


def _sanitize_output_items(raw: str) -> list[JsonValue] | None:
    try:
        output = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(output, list):
        return None
    sanitized: list[JsonValue] = []
    for item in output:
        if not isinstance(item, dict):
            return None
        item_type = item.get("type")
        if item_type in _OMIT_OUTPUT_TYPES:
            if _is_omitted_output_item(item):
                continue
            return None
        if not isinstance(item_type, str):
            return None
        sanitized_item = _sanitize_replay_item(item)
        sanitized.append(sanitized_item)
    return sanitized


def _items_are_json_values(items: list[JsonValue]) -> bool:
    return all(isinstance(item, (dict, list, str, int, float, bool)) or item is None for item in items)
