from __future__ import annotations

import json

from app.core.types import JsonValue
from app.modules.proxy.complete_transcript import (
    deduplicate_exact_replayed_tool_items,
    items_match_for_echo,
    materialize_output_items_from_events,
    output_item_identities_match,
    output_item_identity,
    output_item_identity_is_valid,
    terminal_output_is_valid,
)


def test_terminal_output_is_valid_accepts_object_response_with_list_output() -> None:
    assert terminal_output_is_valid({"id": "resp_1", "output": [{"id": "msg_1", "type": "message"}]})
    assert terminal_output_is_valid({"id": "resp_1"})
    assert terminal_output_is_valid({})
    assert not terminal_output_is_valid({"id": "resp_1", "output": [{"type": "message", "role": "assistant"}]})
    assert not terminal_output_is_valid(None)
    assert not terminal_output_is_valid([])
    assert not terminal_output_is_valid({"output": None})
    assert not terminal_output_is_valid({"output": {}})
    assert not terminal_output_is_valid({"output": ["not-an-object"]})


def test_materialize_rejects_terminal_only_assistant_message_missing_id() -> None:
    missing_id = _spool_event(
        {
            "type": "response.completed",
            "response": {"id": "resp_1", "output": [{"type": "message", "role": "assistant", "content": []}]},
        }
    )
    with_id = _spool_event(
        {
            "type": "response.completed",
            "response": {
                "id": "resp_1",
                "output": [{"id": "msg_1", "type": "message", "role": "assistant", "content": []}],
            },
        }
    )

    assert materialize_output_items_from_events([missing_id]) is None
    assert materialize_output_items_from_events([with_id]) == [
        {"id": "msg_1", "type": "message", "role": "assistant", "content": []}
    ]


def _spool_event(payload: JsonValue) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def _item_event(event_type: str, output_index: int, item: JsonValue) -> str:
    return _spool_event({"type": event_type, "output_index": output_index, "item": item})


def _completed_event(output: JsonValue = []) -> str:
    return _spool_event({"type": "response.completed", "response": {"id": "resp_1", "output": output}})


def test_materializer_recovers_items_from_done_events_with_empty_terminal_output() -> None:
    message = {"id": "msg_1", "type": "message", "role": "assistant", "content": "done"}
    events = [
        _item_event("response.output_item.added", 0, message),
        _item_event("response.output_item.done", 0, message),
        _completed_event(),
    ]

    assert materialize_output_items_from_events(events) == [message]


def test_materializer_prefers_terminal_output_when_present_and_consistent() -> None:
    message = {"id": "msg_1", "type": "message", "role": "assistant", "content": "done"}
    events = [
        _item_event("response.output_item.done", 0, message),
        _completed_event([message]),
    ]

    assert materialize_output_items_from_events(events) == [message]


def test_materializer_fails_closed_on_malformed_or_incomplete_spools() -> None:
    completed = _completed_event()
    item = {"id": "m", "type": "message"}
    in_progress = completed.replace("response.completed", "response.in_progress")
    # Missing terminal event.
    assert materialize_output_items_from_events([in_progress]) is None
    # Unfinished added item.
    assert materialize_output_items_from_events([_item_event("response.output_item.added", 0, item), completed]) is None
    # Duplicate output index.
    duplicate = _item_event("response.output_item.done", 0, item)
    assert materialize_output_items_from_events([duplicate, duplicate, completed]) is None
    # Identity mismatch between added and done frames.
    mismatch = _item_event("response.output_item.done", 0, {"id": "other", "type": "message"})
    assert (
        materialize_output_items_from_events([_item_event("response.output_item.added", 0, item), mismatch, completed])
        is None
    )
    # A second terminal completion is a different/corrupt stream.
    assert materialize_output_items_from_events([completed, completed]) is None
    # Lifecycle frames after the terminal response belong to a corrupt stream.
    late_done = _item_event("response.output_item.done", 0, item)
    assert materialize_output_items_from_events([completed, late_done]) is None
    # Non-object terminal output.
    assert materialize_output_items_from_events([_completed_event("nope")]) is None
    # Comment/keepalive blocks and [DONE] are ignored, not fatal.
    assert materialize_output_items_from_events([": keepalive", "data: [DONE]\n\n", completed]) == []


def test_output_item_identity_collects_stable_fields_and_validates_tool_shapes() -> None:
    call = {"id": "item_1", "call_id": "call_1", "type": "function_call", "name": "shell"}
    identity = output_item_identity(call)

    assert identity == {"id": "item_1", "call_id": "call_1", "type": "function_call"}
    assert output_item_identity_is_valid(identity)
    assert output_item_identity_is_valid({"type": "message", "id": "msg_1"})
    assert output_item_identity_is_valid({"type": "compaction"})
    assert not output_item_identity_is_valid({"type": "message"})
    assert not output_item_identity_is_valid({"type": "function_call", "call_id": "call_1"})
    assert not output_item_identity_is_valid({"type": "function_call_output"})


def test_output_item_identity_matching_requires_fields_seen_on_added_item() -> None:
    expected = {"id": "item_1", "call_id": "call_1", "type": "function_call"}

    assert output_item_identities_match(expected, {**expected, "status": "completed"})
    assert not output_item_identities_match(expected, {"call_id": "call_1", "type": "function_call"})
    assert not output_item_identities_match(expected, {**expected, "id": "item_2"})


def test_echo_matching_ignores_provider_item_id_and_omitted_status() -> None:
    stored: JsonValue = {
        "id": "provider_item_1",
        "type": "function_call",
        "call_id": "call_1",
        "name": "shell",
        "arguments": "{}",
        "status": "completed",
    }
    echoed: JsonValue = {
        "id": "provider_item_2",
        "type": "function_call",
        "call_id": "call_1",
        "name": "shell",
        "arguments": "{}",
    }

    assert items_match_for_echo(stored, echoed)
    assert not items_match_for_echo(stored, {**echoed, "status": "failed"})
    assert not items_match_for_echo(stored, {**echoed, "arguments": '{"path":"different"}'})


def test_exact_tool_call_and_output_echoes_are_deduplicated() -> None:
    call = {"id": "item_1", "type": "function_call", "call_id": "call_1", "name": "shell", "arguments": "{}"}
    output = {"type": "function_call_output", "call_id": "call_1", "output": "done"}
    items: list[JsonValue] = [
        {"type": "message", "role": "user", "content": "run"},
        call,
        {**call, "id": "echoed_item"},
        output,
        {**output},
    ]

    assert deduplicate_exact_replayed_tool_items(items) == [items[0], call, output]


def test_tool_echo_deduplication_fails_closed_on_conflicting_content() -> None:
    call = {"id": "item_1", "type": "function_call", "call_id": "call_1", "name": "shell", "arguments": "{}"}
    conflicting = {**call, "arguments": '{"cmd":"rm -rf /"}'}

    assert deduplicate_exact_replayed_tool_items([call, conflicting]) is None


def test_tool_echo_deduplication_preserves_malformed_call_echo() -> None:
    call = {"id": "item_1", "type": "function_call", "call_id": "call_1", "name": "shell", "arguments": "{}"}
    malformed_echo = {**call, "id": None}

    assert deduplicate_exact_replayed_tool_items([call, malformed_echo]) == [call, malformed_echo]
    assert deduplicate_exact_replayed_tool_items([malformed_echo, call]) == [malformed_echo, call]


def test_tool_echo_deduplication_fails_closed_on_conflicting_malformed_call() -> None:
    call = {"id": "item_1", "type": "function_call", "call_id": "call_1", "name": "shell", "arguments": "{}"}
    conflicting_malformed = {**call, "id": None, "arguments": '{"cmd":"rm -rf /"}'}
    matching_malformed = {**call, "id": None}
    conflicting_valid = {**call, "arguments": '{"cmd":"rm -rf /"}'}

    assert deduplicate_exact_replayed_tool_items([call, conflicting_malformed]) is None
    assert deduplicate_exact_replayed_tool_items([matching_malformed, conflicting_valid]) is None


def test_tool_echo_deduplication_preserves_unhashable_malformed_types() -> None:
    malformed: JsonValue = {"type": [], "call_id": "call_1"}

    assert deduplicate_exact_replayed_tool_items([malformed]) == [malformed]
