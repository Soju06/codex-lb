from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.types import JsonValue
from app.modules.proxy.complete_transcript import (
    build_complete_replay_payload,
    build_replay_input_snapshot,
    build_unanchored_root_replay_payload,
    deduplicate_exact_replayed_tool_items,
    derive_replay_input_turn_count,
    items_match_for_echo,
    materialize_output_items_from_events,
    output_item_identities_match,
    output_item_identity,
    output_item_identity_is_valid,
    terminal_output_is_valid,
)
from app.modules.proxy.durable_bridge_repository import (
    DURABLE_BRIDGE_TRANSCRIPT_REJECTED,
    DurableBridgeOperationSnapshot,
    DurableBridgeRepository,
    DurableBridgeTranscriptTurn,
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


def _turn(
    number: int,
    *,
    parent_response_id: str | None,
    response_id: str,
    request_input: list[dict[str, object]],
    output: list[dict[str, object]],
) -> DurableBridgeTranscriptTurn:
    operation = DurableBridgeOperationSnapshot(
        operation_id=f"op_{number}",
        session_id="session",
        request_fingerprint=f"fingerprint_{number}",
        account_id="account",
        model="gpt-test",
        parent_response_id=parent_response_id,
        state="completed",
        response_id=response_id,
        request_text=json.dumps(
            {
                "type": "response.create",
                "model": "gpt-test",
                "previous_response_id": parent_response_id,
                "input": request_input,
            }
        ),
    )
    return DurableBridgeTranscriptTurn(operation=operation, events=(), response_output_items_json=json.dumps(output))


def test_build_complete_replay_payload_inserts_prior_assistant_output() -> None:
    turns = [
        _turn(
            1,
            parent_response_id=None,
            response_id="resp_1",
            request_input=[{"type": "message", "role": "user", "content": "hello"}],
            output=[
                {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "world"}],
                }
            ],
        )
    ]

    replay = build_complete_replay_payload(
        turns,
        continuation_request_text=json.dumps(
            {
                "type": "response.create",
                "model": "gpt-test",
                "previous_response_id": "resp_1",
                "input": [{"type": "message", "role": "user", "content": "follow up"}],
            }
        ),
    )

    assert replay is not None
    roles = [item["role"] for item in json.loads(replay)["input"]]
    assert roles == ["user", "assistant", "user"]


def test_build_complete_replay_payload_rejects_broken_parent_continuation() -> None:
    turns = [
        _turn(
            1,
            parent_response_id=None,
            response_id="resp_1",
            request_input=[{"type": "message", "role": "user", "content": "first"}],
            output=[
                {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "answer"}],
                }
            ],
        ),
    ]

    assert (
        build_complete_replay_payload(
            turns,
            continuation_request_text=json.dumps(
                {
                    "type": "response.create",
                    "model": "gpt-test",
                    "previous_response_id": "not_resp_1",
                    "input": [{"type": "message", "role": "user", "content": "follow up"}],
                }
            ),
        )
        is None
    )


def test_build_unanchored_root_replay_payload_sanitizes_legacy_history() -> None:
    replay = build_unanchored_root_replay_payload(
        json.dumps(
            {
                "type": "response.create",
                "model": "gpt-test",
                "input": [
                    {"type": "message", "role": "user", "content": "hello", "id": "in_1"},
                    {
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "world"}],
                    },
                ],
            }
        )
    )

    assert replay is not None
    items = json.loads(replay)["input"]
    assert [item["role"] for item in items] == ["user", "assistant"]
    assert all("id" not in item for item in items)


def test_build_unanchored_root_replay_payload_rejects_anchored_body() -> None:
    assert (
        build_unanchored_root_replay_payload(
            json.dumps(
                {
                    "type": "response.create",
                    "previous_response_id": "resp_1",
                    "input": [{"type": "message", "role": "user", "content": "delta"}],
                }
            )
        )
        is None
    )


@pytest.mark.parametrize(
    "field, value",
    [
        ("prompt", {"id": "pmpt_account_scoped"}),
        ("uploaded_file", {"id": "file_account_scoped"}),
    ],
)
def test_build_unanchored_root_replay_payload_rejects_account_scoped_top_level_fields(
    field: str,
    value: object,
) -> None:
    body = {
        "type": "response.create",
        "previous_response_id": None,
        "input": [{"type": "message", "role": "user", "content": "history"}],
        field: value,
    }

    assert build_unanchored_root_replay_payload(json.dumps(body)) is None


@pytest.mark.parametrize(
    ("request_text", "expected_turn_count"),
    [
        ('{"input":"first"}', 1),
        ('{"input":[{"type":"message","role":"user","content":"first"}]}', 1),
        (
            '{"client_metadata":{"codex_lb_operation_id":"op-root"},'
            '"input":[{"type":"message","role":"user","content":"first"}]}',
            1,
        ),
        (
            '{"input":[{"type":"message","role":"user","content":"first"},'
            '{"type":"message","role":"assistant","content":[{"type":"output_text","text":"answer"}]},'
            '{"type":"message","role":"user","content":"second"}]}',
            2,
        ),
        (
            '{"input":[{"type":"message","role":"user","content":"run it"},'
            '{"type":"function_call","call_id":"call_1","name":"lookup","arguments":"{}"},'
            '{"type":"function_call_output","call_id":"call_1","output":"done"},'
            '{"type":"function_call","call_id":"call_2","name":"lookup","arguments":"{}"},'
            '{"type":"function_call_output","call_id":"call_2","output":"done"}]}',
            3,
        ),
        ('{"input":[{"type":"message"}]}', None),
        ('{"previous_response_id":"resp_1","input":"first"}', None),
        # An assistant message that does not directly follow a counted
        # user/tool boundary has no provable turn depth and fails closed.
        (
            '{"input":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"a"}]},'
            '{"type":"message","role":"user","content":"first"}]}',
            None,
        ),
        (
            '{"input":[{"type":"message","role":"user","content":"first"},'
            '{"type":"message","role":"assistant","content":[{"type":"output_text","text":"a"}]},'
            '{"type":"message","role":"assistant","content":[{"type":"output_text","text":"b"}]}]}',
            None,
        ),
    ],
)
def test_derive_replay_input_turn_count_validates_root_history(
    request_text: str,
    expected_turn_count: int | None,
) -> None:
    assert derive_replay_input_turn_count(request_text) == expected_turn_count


def test_derive_replay_input_turn_count_fails_closed_for_assistant_heavy_history() -> None:
    """A root with one user message and many assistants fails closed.

    The account-neutral validator accepts assistant messages, so an
    assistant-heavy root reaches this counter. Counting only the single user
    boundary would admit it under ``max_turns`` despite an unprovable depth;
    the reviewer's example (1 user + 256 assistants) must be rejected.
    """
    items: list[dict[str, object]] = [{"type": "message", "role": "user", "content": "hi"}]
    items += [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"a{i}"}]}
        for i in range(256)
    ]
    assert derive_replay_input_turn_count(json.dumps({"input": items})) is None


def test_derive_replay_input_turn_count_keeps_alternating_history() -> None:
    """A normal alternating user/assistant history still counts as before."""
    request_text = json.dumps(
        {
            "input": [
                {"type": "message", "role": "user", "content": "first"},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "answer"}]},
                {"type": "message", "role": "user", "content": "second"},
            ]
        }
    )
    assert derive_replay_input_turn_count(request_text) == 2


def test_build_replay_input_snapshot_is_self_contained_and_strips_ids() -> None:
    snapshot = build_replay_input_snapshot(
        [],
        request_text=json.dumps(
            {
                "type": "response.create",
                "model": "gpt-test",
                "previous_response_id": "stale",
                "input": [{"type": "message", "role": "user", "content": "hello", "id": "in_1"}],
            }
        ),
        response_output_items_json=json.dumps(
            [
                {
                    "type": "message",
                    "id": "msg_1",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "world"}],
                },
                {"type": "reasoning", "id": "rs_1", "summary": []},
            ]
        ),
    )

    assert snapshot is not None
    items = json.loads(snapshot)
    assert [item["role"] for item in items] == ["user", "assistant"]
    assert all("id" not in item for item in items)


def test_build_replay_input_snapshot_rejects_bounds() -> None:
    assert (
        build_replay_input_snapshot(
            [],
            request_text=json.dumps(
                {"type": "response.create", "input": [{"type": "message", "role": "user", "content": "hello"}]}
            ),
            response_output_items_json=json.dumps(
                [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}]
            ),
            max_input_items=1,
        )
        is None
    )


@pytest.mark.asyncio
async def test_complete_transcript_prefers_snapshot_when_parent_chain_is_missing() -> None:
    row = SimpleNamespace(
        operation_id="op_snapshot",
        session_id="session",
        request_fingerprint="fingerprint",
        account_id="account",
        model="gpt-test",
        parent_response_id="purged-parent",
        state="completed",
        response_id="resp_snapshot",
        recovery_dispatch_count=0,
        request_text=json.dumps(
            {
                "type": "response.create",
                "model": "gpt-test",
                "previous_response_id": "purged-parent",
                "input": [{"type": "message", "role": "user", "content": "old delta"}],
            }
        ),
        event_spool_complete=True,
        transcript_version=1,
        response_output_items_json="[]",
        response_output_items_complete=True,
        response_replay_input_json=json.dumps(
            [
                {"type": "message", "role": "user", "content": "first"},
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "answer"}],
                },
            ]
        ),
        response_replay_input_complete=True,
        response_replay_input_turn_count=3,
    )

    class _Session:
        async def scalar(self, statement: object) -> object:
            return row

    turns = await DurableBridgeRepository(cast(AsyncSession, _Session())).get_complete_transcript(
        response_id="resp_snapshot"
    )

    assert isinstance(turns, list)
    assert len(turns) == 1
    assert turns[0].replay_input_includes_response_output is True
    assert turns[0].represented_turn_count == 3
    # An over-bound snapshot is a control rejection, not a missing chain.
    assert (
        await DurableBridgeRepository(cast(AsyncSession, _Session())).get_complete_transcript(
            response_id="resp_snapshot",
            max_turns=2,
        )
        is DURABLE_BRIDGE_TRANSCRIPT_REJECTED
    )
    row.request_text = json.dumps(
        {
            "type": "response.create",
            "model": "gpt-test",
            "previous_response_id": "purged-parent",
            "instructions": "x" * 600,
            "input": [{"type": "message", "role": "user", "content": "old delta"}],
        }
    )
    # The retained snapshot itself is small, but the synthetic request also
    # carries the original payload fields and must stay within max_bytes.
    assert (
        await DurableBridgeRepository(cast(AsyncSession, _Session())).get_complete_transcript(
            response_id="resp_snapshot",
            max_bytes=512,
        )
        is DURABLE_BRIDGE_TRANSCRIPT_REJECTED
    )
    replay = build_complete_replay_payload(
        turns,
        continuation_request_text=json.dumps(
            {
                "type": "response.create",
                "model": "gpt-test",
                "previous_response_id": "resp_snapshot",
                "input": [{"type": "message", "role": "user", "content": "continue"}],
            }
        ),
    )
    assert replay is not None
    assert [item["role"] for item in json.loads(replay)["input"]] == ["user", "assistant", "user"]

    # Rows created before the turn-count migration carry the zero sentinel;
    # their historical depth is unknown and must not be replayed. This is a
    # control rejection (unprovable depth), distinct from a missing chain.
    row.response_replay_input_turn_count = 0
    assert (
        await DurableBridgeRepository(cast(AsyncSession, _Session())).get_complete_transcript(
            response_id="resp_snapshot",
        )
        is DURABLE_BRIDGE_TRANSCRIPT_REJECTED
    )


@pytest.mark.parametrize(
    ("persisted_turn_count", "max_turns", "expected_turn_count"),
    [(0, 1, None), (1, 1, 1), (2, 1, None)],
)
@pytest.mark.asyncio
async def test_complete_transcript_bounds_unsnapshotted_root_by_persisted_depth(
    persisted_turn_count: int,
    max_turns: int,
    expected_turn_count: int | None,
) -> None:
    row = SimpleNamespace(
        operation_id="op_root",
        session_id="session",
        request_fingerprint="fingerprint",
        account_id="account",
        model="gpt-test",
        parent_response_id=None,
        state="completed",
        response_id="resp_root",
        recovery_dispatch_count=0,
        request_text=json.dumps(
            {
                "type": "response.create",
                "model": "gpt-test",
                "input": [
                    {"type": "message", "role": "user", "content": "first"},
                    {"type": "message", "role": "assistant", "content": "answer"},
                    {"type": "message", "role": "user", "content": "second"},
                ],
            }
        ),
        event_spool_complete=False,
        transcript_version=1,
        response_output_items_json=json.dumps(
            [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}]
        ),
        response_output_items_complete=True,
        response_replay_input_json=None,
        response_replay_input_complete=False,
        response_replay_input_turn_count=persisted_turn_count,
    )

    class _Session:
        async def scalar(self, statement: object) -> object:
            return row

    repository = DurableBridgeRepository(cast(AsyncSession, _Session()))
    turns = await repository.get_complete_transcript(response_id="resp_root", max_turns=max_turns)
    if expected_turn_count is None:
        # A root row exists but its persisted depth cannot prove a replay
        # within the bound: a control rejection, not a missing chain.
        assert turns is DURABLE_BRIDGE_TRANSCRIPT_REJECTED
    else:
        assert isinstance(turns, list)
        assert len(turns) == 1
        assert turns[0].represented_turn_count == expected_turn_count


@pytest.mark.parametrize("max_turns", [1, 2, 3])
@pytest.mark.asyncio
async def test_complete_transcript_accumulates_unsnapshotted_chain_depth(max_turns: int) -> None:
    rows = [
        replace(
            _turn(
                number,
                parent_response_id=f"resp_{number - 1}" if number > 1 else None,
                response_id=f"resp_{number}",
                request_input=[],
                output=[],
            ).operation,
            response_output_items_complete=True,
            response_output_items_json="[]",
            response_replay_input_turn_count=1,
        )
        for number in (3, 2, 1)
    ]

    class Session:
        async def scalar(self, _statement: object) -> object:
            return rows.pop(0)

    turns = await DurableBridgeRepository(cast(AsyncSession, Session())).get_complete_transcript(
        response_id="resp_3",
        max_turns=max_turns,
    )
    if max_turns < 3:
        # The chain exists but exceeds the configured turn bound: a control
        # rejection, distinct from a genuinely absent transcript.
        assert turns is DURABLE_BRIDGE_TRANSCRIPT_REJECTED
    else:
        assert isinstance(turns, list)
        assert [turn.operation.response_id for turn in turns] == ["resp_1", "resp_2", "resp_3"]
        assert sum(turn.represented_turn_count for turn in turns) == 3
