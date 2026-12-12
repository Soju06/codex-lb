from __future__ import annotations

import json
from collections.abc import Iterator

import pytest

from app.modules.proxy._service.http_bridge import rejected_encrypted_content as rec
from tests.simulation.virtual_time import VirtualClock

MESSAGE = {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}


def _body(*items: object) -> str:
    return json.dumps({"model": "gpt-5.5", "input": list(items)}, separators=(",", ":"))


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    rec.reset()
    yield
    rec.reset()


@pytest.mark.parametrize(
    ("event_type", "payload", "expected"),
    [
        ("error", {"error": {"code": "invalid_encrypted_content", "message": "x"}}, True),
        ("response.failed", {"response": {"error": {"code": "invalid_encrypted_content"}}}, True),
        (
            "error",
            {
                "error": {
                    "code": "thinking_signature_invalid",
                    "message": "The encrypted content could not be verified.",
                }
            },
            True,
        ),
        ("error", {"error": {"code": "rate_limit_exceeded", "message": "slow"}}, False),
        ("response.completed", {"response": {"error": {"code": "invalid_encrypted_content"}}}, False),
        ("error", None, False),
        ("error", {"error": "invalid_encrypted_content"}, False),
    ],
)
def test_detects_invalid_encrypted_content_events(event_type: str, payload: dict | None, expected: bool) -> None:
    assert rec.is_invalid_encrypted_content_event(event_type, payload) is expected


def test_body_is_byte_identical_when_nothing_matches() -> None:
    text = _body(MESSAGE, {"type": "reasoning", "encrypted_content": "gAAAA-a"})
    assert rec.strip_rejected(text) == (text, 0)
    assert rec.record_rejected(_body(MESSAGE), None, "not json") == 0
    assert rec.strip_rejected(text) == (text, 0)


def test_only_recorded_reasoning_and_compaction_ciphertext_is_dropped() -> None:
    rejected = _body(
        MESSAGE,
        {"type": "reasoning", "summary": [], "encrypted_content": "gAAAA-a"},
        {"type": "compaction", "encrypted_content": "gAAAA-b"},
    )
    assert rec.record_rejected(rejected) == 2

    later = _body(
        MESSAGE,
        {"type": "reasoning", "encrypted_content": "gAAAA-a"},
        {"type": "compaction", "encrypted_content": "gAAAA-b"},
        {"type": "reasoning", "encrypted_content": "gAAAA-new"},
        {"type": "message", "role": "assistant", "encrypted_content": "gAAAA-a"},
    )
    stripped, dropped = rec.strip_rejected(later)

    assert dropped == 2
    body = json.loads(stripped)
    assert body["model"] == "gpt-5.5"
    assert [item.get("encrypted_content") for item in body["input"]] == [None, "gAAAA-new", "gAAAA-a"]
    assert body["input"][0] == MESSAGE


def test_single_object_input_becomes_empty_list() -> None:
    rec.record_rejected(_body({"type": "reasoning", "encrypted_content": "gAAAA-a"}))
    stripped, dropped = rec.strip_rejected(json.dumps({"input": {"type": "reasoning", "encrypted_content": "gAAAA-a"}}))
    assert (json.loads(stripped)["input"], dropped) == ([], 1)


def test_entries_expire() -> None:
    clock = VirtualClock()
    rec.record_rejected(_body({"type": "reasoning", "encrypted_content": "gAAAA-a"}), clock=clock)
    text = _body({"type": "reasoning", "encrypted_content": "gAAAA-a"})
    assert rec.strip_rejected(text, clock=clock)[1] == 1
    clock.advance(rec._TTL_SECONDS + 1)
    assert rec.strip_rejected(text, clock=clock) == (text, 0)


def test_entries_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rec, "_MAX_ENTRIES", 3)
    for n in range(5):
        rec.record_rejected(_body({"type": "reasoning", "encrypted_content": f"c{n}"}))
    assert rec.strip_rejected(_body({"type": "reasoning", "encrypted_content": "c0"}))[1] == 0
    assert rec.strip_rejected(_body({"type": "reasoning", "encrypted_content": "c4"}))[1] == 1
