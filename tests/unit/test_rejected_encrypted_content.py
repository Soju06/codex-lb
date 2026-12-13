from __future__ import annotations

import asyncio
import contextlib
import json
from collections import deque
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import anyio
import pytest

from app.core.clients.proxy_websocket import UpstreamWebSocket
from app.core.clock import REAL_CLOCK
from app.db.models import AccountStatus
from app.modules.proxy import service as proxy_service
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


def test_non_string_or_unhashable_item_type_is_ignored_without_error() -> None:
    unhashable_items = (
        {"type": [], "encrypted_content": "x"},
        {"type": {}, "encrypted_content": "y"},
        {"type": 123, "encrypted_content": "z"},
        {"type": None, "encrypted_content": "n"},
    )
    assert rec.record_rejected(_body(*unhashable_items)) == 0
    assert rec.record_rejected(_body({"type": "reasoning", "encrypted_content": "gAAAA-a"})) == 1

    later = _body(MESSAGE, *unhashable_items, {"type": "reasoning", "encrypted_content": "gAAAA-a"})
    stripped, dropped = rec.strip_rejected(later)
    assert dropped == 1
    assert json.loads(stripped)["input"] == [MESSAGE, *unhashable_items]


@pytest.mark.asyncio
async def test_retry_refusal_does_not_double_decrement_draining_queue_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = proxy_service.ProxyService(cast(Any, contextlib.nullcontext()))
    rejected_request_text = _body(MESSAGE, {"type": "reasoning", "encrypted_content": "gAAAA-a"})
    request_a = proxy_service._WebSocketRequestState(
        request_id="req-iec-a",
        model="gpt-5.5",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=REAL_CLOCK.monotonic(),
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        transport="http",
        skip_request_log=True,
        request_text=rejected_request_text,
    )
    session = proxy_service._HTTPBridgeSession(
        key=proxy_service._HTTPBridgeSessionKey("prompt_cache", "iec-drain-slot", None),
        headers={},
        affinity=proxy_service._AffinityPolicy(),
        request_model="gpt-5.5",
        account=cast(Any, SimpleNamespace(id="acc-iec-drain", status=AccountStatus.ACTIVE)),
        upstream=cast(UpstreamWebSocket, SimpleNamespace(close=AsyncMock())),
        upstream_control=proxy_service._WebSocketUpstreamControl(),
        pending_requests=deque(),
        pending_lock=anyio.Lock(),
        response_create_gate=asyncio.Semaphore(1),
        queued_request_count=0,
        last_used_at=1.0,
        idle_ttl_seconds=120.0,
    )

    async def allow_retry_while_a_detaches(*_args: object, **_kwargs: object) -> bool:
        # Simulate request B claiming a queue slot before waiting on the create
        # gate, and request A detaching while retry admission is in flight.
        async with session.pending_lock:
            session.queued_request_count += 1
        assert await service._detach_http_bridge_request(session, request_state=request_a) is True
        return True

    monkeypatch.setattr(service, "_http_bridge_precreated_retry_allowed", allow_retry_while_a_detaches)

    retried = await service._retry_http_bridge_invalid_encrypted_content_request(
        session,
        request_a,
        event_type="error",
        payload={"error": {"code": "invalid_encrypted_content", "message": "bad"}},
        has_other_pending_requests=False,
    )

    assert retried is False
    assert request_a.draining_until_terminal is True
    assert request_a not in session.pending_requests
    assert session.queued_request_count == 1
