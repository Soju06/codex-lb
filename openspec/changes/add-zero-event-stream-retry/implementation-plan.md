# Zero-Event Stream Retry Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a CLB-owned, opt-in, single replacement for sent-but-unconfirmed streaming Chat failures that produced no application event and no downstream business output, covering typed peer-1011 and exact no-close-frame failures.

**Architecture:** The DSH 0.2.0 plugin sends a new header and keeps its existing pre-dispatch header and host fence. CLB parses the allowance, records typed physical-attempt evidence before finalization, and performs at most one replacement inside the same logical HTTP request. The replacement must preserve the actual sending account, final Lite frame, cache identity, original deadline, and single logical reservation settlement.

**Tech Stack:** Python 3.13+, FastAPI/AnyIO, pytest, Node.js >=24.9.0, node:test, OpenSpec CLI 1.11.0.

**Spec:** `openspec/changes/add-zero-event-stream-retry/design.md` and `openspec/changes/add-zero-event-stream-retry/specs/chat-completions-compat/spec.md`.

## Global Constraints

- First release exposes `retries=0..1` only; N=2 is out of scope.
- Generic HTTP 502/503, local watchdog 1011, unknown close provenance, and any application event or downstream business output are ineligible.
- SSE `: keepalive` comments are not application events or business output; dispatch-recovery v1 `output_started` semantics remain unchanged.
- Both eligible categories remain `sent_unconfirmed`; never relabel them `not_dispatched`.
- Typed evidence must reach the coordinator before `response.failed`/EOF publication, reservation release, or logical error-row write.
- Replacement must preserve actual account, final Lite frame, and final cache identity; mismatch fails closed.
- DSH plugin baseline is 0.2.0: retain `X-Codex-LB-Pre-Dispatch-Retry` and host fence; do not restore legacy `X-Codex-LB-Dispatch-Recovery` or the old transport probe.
- After acceptance, DSH defaults to one retry; 0 omits the new header. CLB without the new header keeps existing behavior.
- No database migration, no new global `CODEX_LB_*` setting, no payload/header/credential logging, and no online deployment in this task.
- Preserve all pre-existing uncommitted CLB disconnect-diagnostics edits; stage only files owned by each task.

---

## Shared Test Fixtures

Add these imports to `tests/integration/test_chat_zero_event_retry.py`:

```python
from tests.integration.test_http_responses_bridge import (
    _FakeBridgeUpstreamWebSocket,
    _FakeUpstreamMessage,
    _ReasoningThenAbruptCloseUpstreamWebSocket,
)
```

Define the zero-event no-close-frame fixture once in that file:

```python
class _NoCloseAfterSendUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        await self._messages.put(
            _FakeUpstreamMessage("error", error="no close frame received or sent")
        )
```

Use `_FakeBridgeUpstreamWebSocket()` for a successful replacement and `_ReasoningThenAbruptCloseUpstreamWebSocket()` for the buffered-reasoning negative case.

Add the request-log count helper used by the integration assertions:

```python
from sqlalchemy import func, select
from app.db.models import RequestLog
from app.db.session import SessionLocal


async def _request_log_count(*, status: str) -> int:
    async with SessionLocal() as session:
        return (
            await session.execute(
                select(func.count()).select_from(RequestLog).where(RequestLog.status == status)
            )
        ).scalar_one()
```

### Task 1: Add the zero-event retry protocol parser

**Files:**
- Modify: `app/core/openai/dispatch_recovery.py`
- Test: `tests/unit/test_dispatch_recovery.py` (create if absent; otherwise extend the existing dispatch-recovery unit file)

**Interfaces:**
- Produces: `ZERO_EVENT_RETRY_HEADER: str`, `ChatZeroEventRetry`, `parse_chat_zero_event_retry(values: Sequence[str]) -> ChatZeroEventRetry | None`.

- [ ] **Step 1: Write the failing parser tests**

```python
from app.core.openai.dispatch_recovery import (
    ZERO_EVENT_RETRY_HEADER,
    ChatZeroEventRetry,
    parse_chat_zero_event_retry,
)


def test_zero_event_retry_header_value():
    assert ZERO_EVENT_RETRY_HEADER == "x-codex-lb-zero-event-retry"


def test_parse_zero_event_retry_accepts_one_replacement():
    parsed = parse_chat_zero_event_retry(["v=1; retries=1; initial-backoff-ms=1000"])
    assert parsed == ChatZeroEventRetry(max_retries=1, initial_backoff_ms=1000)
    assert parsed.delay(0) == 1.0


def test_parse_zero_event_retry_missing_or_malformed_is_inactive():
    assert parse_chat_zero_event_retry([]) is None
    assert parse_chat_zero_event_retry(["v=1; retries=2; initial-backoff-ms=0"]) is None
    assert parse_chat_zero_event_retry(["v=1; retries=-1; initial-backoff-ms=0"]) is None
    assert parse_chat_zero_event_retry(["v=1; retries=1; initial-backoff-ms=10001"]) is None
    assert parse_chat_zero_event_retry(["v=1; retries=1; initial-backoff-ms=0", "v=1; retries=1; initial-backoff-ms=0"]) is None
```

- [ ] **Step 2: Run the test and verify it fails**

Run: `uv run pytest tests/unit/test_dispatch_recovery.py -q`
Expected: FAIL because the new header, dataclass, and parser do not exist.

- [ ] **Step 3: Implement the parser without changing v1**

```python
ZERO_EVENT_RETRY_HEADER = "x-codex-lb-zero-event-retry"
_ZERO_EVENT_RETRY_VALUE = re.compile(
    r"[ \t]*v=1[ \t]*;[ \t]*retries=([0-1])[ \t]*;[ \t]*initial-backoff-ms=([0-9]{1,5})[ \t]*"
)


@dataclass(slots=True)
class ChatZeroEventRetry:
    max_retries: int
    initial_backoff_ms: int

    def delay(self, index: int) -> float:
        return min(10_000, self.initial_backoff_ms * 2**index) / 1000


def parse_chat_zero_event_retry(values: Sequence[str]) -> ChatZeroEventRetry | None:
    match = _ZERO_EVENT_RETRY_VALUE.fullmatch(values[0]) if len(values) == 1 else None
    if match is None or int(match[2]) > 10_000:
        return None
    return ChatZeroEventRetry(int(match[1]), int(match[2]))
```

- [ ] **Step 4: Run the parser tests**

Run: `uv run pytest tests/unit/test_dispatch_recovery.py -q`
Expected: PASS.

- [ ] **Step 5: Commit only task-owned files if the execution workflow uses commits**

```bash
git add app/core/openai/dispatch_recovery.py tests/unit/test_dispatch_recovery.py
git commit -m "feat: parse zero-event stream retry allowance"
```

---

### Task 2: Add typed failure evidence and eligibility

**Files:**
- Create: `app/modules/proxy/_service/http_bridge/zero_event_recovery.py`
- Test: `tests/unit/test_zero_event_recovery.py`

**Interfaces:**
- Produces: `ZeroEventFailureKind`, `ZeroEventAttemptEvidence`, `ZeroEventRetryIdentity`, `is_zero_event_retry_eligible`, `zero_event_identity_matches`, `record_zero_event_evidence`, `take_zero_event_evidence`, `log_zero_event_decision`.

- [ ] **Step 1: Write failing eligibility and evidence tests**

```python
from app.modules.proxy._service.http_bridge.zero_event_recovery import (
    ZeroEventAttemptEvidence,
    ZeroEventFailureKind,
    is_zero_event_retry_eligible,
)


def _evidence(**changes):
    base = dict(
        failure_kind=ZeroEventFailureKind.NO_CLOSE_FRAME,
        close_origin="none",
        close_code=None,
        sent_unconfirmed=True,
        application_event_seen=False,
        downstream_business_yielded=False,
    )
    base.update(changes)
    return ZeroEventAttemptEvidence(**base)


def test_exact_no_close_frame_is_eligible():
    assert is_zero_event_retry_eligible(
        _evidence(), budget_remaining=True, deadline_live=True, cancelled=False
    )


def test_peer_1011_is_eligible_only_with_peer_provenance():
    assert is_zero_event_retry_eligible(
        _evidence(failure_kind=ZeroEventFailureKind.PEER_1011, close_origin="peer", close_code=1011),
        budget_remaining=True,
        deadline_live=True,
        cancelled=False,
    )
    assert not is_zero_event_retry_eligible(
        _evidence(failure_kind=ZeroEventFailureKind.PEER_1011, close_origin="local", close_code=1011),
        budget_remaining=True,
        deadline_live=True,
        cancelled=False,
    )


def test_application_event_or_business_yield_blocks_retry():
    assert not is_zero_event_retry_eligible(
        _evidence(application_event_seen=True), budget_remaining=True, deadline_live=True, cancelled=False
    )
    assert not is_zero_event_retry_eligible(
        _evidence(downstream_business_yielded=True), budget_remaining=True, deadline_live=True, cancelled=False
    )


def test_identity_match_requires_both_sides():
    from app.modules.proxy._service.http_bridge.zero_event_recovery import (
        ZeroEventRetryIdentity,
        zero_event_identity_matches,
    )

    identity = ZeroEventRetryIdentity("account-a", "frame-digest", "cache-a")
    assert zero_event_identity_matches(identity, identity)
    assert not zero_event_identity_matches(identity, None)
    assert not zero_event_identity_matches(None, identity)
    assert not zero_event_identity_matches(
        identity, ZeroEventRetryIdentity("account-b", "frame-digest", "cache-a")
    )


def test_budget_deadline_and_cancellation_block_retry():
    assert not is_zero_event_retry_eligible(
        _evidence(), budget_remaining=False, deadline_live=True, cancelled=False
    )
    assert not is_zero_event_retry_eligible(
        _evidence(), budget_remaining=True, deadline_live=False, cancelled=False
    )
    assert not is_zero_event_retry_eligible(
        _evidence(), budget_remaining=True, deadline_live=True, cancelled=True
    )
```

- [ ] **Step 2: Run the test and verify it fails**

Run: `uv run pytest tests/unit/test_zero_event_recovery.py -q`
Expected: FAIL because the module does not exist.

- [ ] **Step 3: Implement the focused module**

```python
from __future__ import annotations

import logging
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

logger = logging.getLogger("app.modules.proxy.service")


class ZeroEventFailureKind(StrEnum):
    PEER_1011 = "peer_1011"
    NO_CLOSE_FRAME = "no_close_frame"


@dataclass(frozen=True, slots=True)
class ZeroEventAttemptEvidence:
    failure_kind: ZeroEventFailureKind
    close_origin: Literal["peer", "local", "none", "unknown"]
    close_code: int | None
    sent_unconfirmed: bool
    application_event_seen: bool
    downstream_business_yielded: bool


@dataclass(frozen=True, slots=True)
class ZeroEventRetryIdentity:
    account_id: str
    lite_frame_digest: str | None
    cache_identity: str


def zero_event_identity_matches(
    current: ZeroEventRetryIdentity | None, replacement: ZeroEventRetryIdentity | None
) -> bool:
    return current is not None and current == replacement


def is_zero_event_retry_eligible(
    evidence: ZeroEventAttemptEvidence,
    *,
    budget_remaining: bool,
    deadline_live: bool,
    cancelled: bool,
) -> bool:
    if cancelled or not deadline_live or not budget_remaining:
        return False
    if not evidence.sent_unconfirmed or evidence.application_event_seen or evidence.downstream_business_yielded:
        return False
    if evidence.failure_kind is ZeroEventFailureKind.PEER_1011:
        return evidence.close_origin == "peer" and evidence.close_code == 1011
    if evidence.failure_kind is ZeroEventFailureKind.NO_CLOSE_FRAME:
        return evidence.close_origin == "none" and evidence.close_code is None
    return False


_current_evidence: ContextVar[ZeroEventAttemptEvidence | None] = ContextVar(
    "zero_event_attempt_evidence", default=None
)


def record_zero_event_evidence(evidence: ZeroEventAttemptEvidence | None) -> None:
    _current_evidence.set(evidence)


def take_zero_event_evidence() -> ZeroEventAttemptEvidence | None:
    return _current_evidence.get()


def log_zero_event_decision(
    *,
    request_id: str,
    attempt: int,
    evidence: ZeroEventAttemptEvidence | None,
    outcome: str,
    stop_reason: str | None = None,
) -> None:
    logger.info(
        "chat_bridge_zero_event_retry request_id=%s attempt=%d failure_kind=%s close_origin=%s "
        "close_code=%s application_event_seen=%s downstream_business_yielded=%s outcome=%s stop_reason=%s",
        request_id,
        attempt,
        evidence.failure_kind.value if evidence else None,
        evidence.close_origin if evidence else None,
        evidence.close_code if evidence else None,
        evidence.application_event_seen if evidence else None,
        evidence.downstream_business_yielded if evidence else None,
        outcome,
        stop_reason,
    )
```

- [ ] **Step 4: Run the eligibility tests**

Run: `uv run pytest tests/unit/test_zero_event_recovery.py -q`
Expected: PASS.

- [ ] **Step 5: Commit task-owned files if commits are used**

```bash
git add app/modules/proxy/_service/http_bridge/zero_event_recovery.py tests/unit/test_zero_event_recovery.py
git commit -m "feat: add typed zero-event retry evidence"
```

---

### Task 3: Record application events and close provenance

**Files:**
- Modify: `app/modules/proxy/_service/support.py`
- Modify: `app/modules/proxy/_service/http_bridge/upstream_events.py`
- Modify: `app/core/clients/proxy_websocket.py`
- Test: `tests/unit/test_zero_event_recovery.py`
- Test: `tests/integration/test_chat_zero_event_retry.py` (create)

**Interfaces:**
- Adds to `_WebSocketRequestState`: `application_event_seen: bool = False`, `zero_event_identity: ZeroEventRetryIdentity | None = None`, `zero_event_pending_settlement: bool = False`, `zero_event_close_origin: str = "unknown"`, `zero_event_close_code: int | None = None`, `zero_event_retry_allowed: bool = False`.
- Produces: `classify_zero_event_failure(*, close_origin: str, close_code: int | None, error_message: str) -> ZeroEventFailureKind | None`.

- [ ] **Step 1: Add failing classifier tests**

```python
from app.modules.proxy._service.http_bridge.zero_event_recovery import (
    ZeroEventFailureKind,
    classify_zero_event_failure,
)


def test_classify_peer_1011():
    assert classify_zero_event_failure(
        close_origin="peer",
        close_code=1011,
        error_message="received 1011 (internal error) keepalive ping timeout; then sent 1011",
    ) is ZeroEventFailureKind.PEER_1011


def test_classify_exact_no_close_frame():
    assert classify_zero_event_failure(
        close_origin="none",
        close_code=None,
        error_message="Upstream websocket closed before response.completed: no close frame received or sent",
    ) is ZeroEventFailureKind.NO_CLOSE_FRAME


def test_generic_502_local_and_unknown_are_not_classified():
    assert classify_zero_event_failure(close_origin="local", close_code=1011, error_message="watchdog") is None
    assert classify_zero_event_failure(close_origin="unknown", close_code=None, error_message="no close frame") is None
    assert classify_zero_event_failure(close_origin="none", close_code=None, error_message="generic 502") is None
```

- [ ] **Step 2: Run the tests and verify they fail**

Run: `uv run pytest tests/unit/test_zero_event_recovery.py -q`
Expected: FAIL because `classify_zero_event_failure` is missing.

- [ ] **Step 3: Implement the classifier and request-state witness**

```python
def classify_zero_event_failure(
    *, close_origin: str, close_code: int | None, error_message: str
) -> ZeroEventFailureKind | None:
    if close_origin == "peer" and close_code == 1011 and "keepalive ping timeout" in error_message.lower():
        return ZeroEventFailureKind.PEER_1011
    if (
        close_origin == "none"
        and close_code is None
        and "no close frame received or sent" in error_message.lower()
    ):
        return ZeroEventFailureKind.NO_CLOSE_FRAME
    return None
```

In `_WebSocketRequestState`, add the three fields from the interface block. In `upstream_events.py`, set `request_state.application_event_seen = True` immediately after any upstream application event is decoded and before reasoning/text buffering. In `proxy_websocket.py`, expose the existing sent/received close ordering as `close_origin` (`peer`, `local`, `none`, or `unknown`) on the failure evidence passed to the finalizer; do not infer peer-first from code/reason alone.

- [ ] **Step 4: Add an integration test proving buffered reasoning blocks retry**

Use the existing `_install_bridge`, `_post_chat`, and fake upstream helpers. The first upstream connection receives `response.create`, emits a reasoning event that is buffered rather than counted, then drops without a close frame. Send the new header with N=1.

```python
@pytest.mark.asyncio
async def test_buffered_reasoning_blocks_zero_event_retry(async_client, monkeypatch):
    upstream = _ReasoningThenAbruptCloseUpstreamWebSocket()
    connects = await _install_bridge(async_client, monkeypatch, [upstream])
    response = await _post_chat(
        async_client,
        "preserve-serial",
        stream=True,
        headers={"X-Codex-LB-Zero-Event-Retry": "v=1; retries=1; initial-backoff-ms=0"},
    )
    assert len(connects) == 1
    assert upstream.sent_text == 1
    assert response.status_code == 502
```

- [ ] **Step 5: Run unit and integration tests**

Run: `uv run pytest tests/unit/test_zero_event_recovery.py tests/integration/test_chat_zero_event_retry.py -q`
Expected: PASS.

- [ ] **Step 6: Commit task-owned files if commits are used**

```bash
git add app/modules/proxy/_service/support.py app/modules/proxy/_service/http_bridge/upstream_events.py app/core/clients/proxy_websocket.py app/modules/proxy/_service/http_bridge/zero_event_recovery.py tests/unit/test_zero_event_recovery.py tests/integration/test_chat_zero_event_retry.py
git commit -m "feat: record zero-event application and close evidence"
```

---

### Task 4: Gate finalization until the retry decision

**Files:**
- Modify: `app/modules/proxy/_service/websocket/mixin.py`
- Modify: `app/modules/proxy/_service/http_bridge/zero_event_recovery.py`
- Test: `tests/integration/test_chat_zero_event_retry.py`

**Interfaces:**
- Consumes: `ZeroEventAttemptEvidence`, `classify_zero_event_failure`, `record_zero_event_evidence`.
- Produces: request-local `zero_event_pending_settlement` behavior that defers terminal publication, reservation release, and error-row write only while an eligible retry decision is pending.

- [ ] **Step 1: Write the failing ordering test**

The first fake upstream connection receives `response.create`, emits no application event, and drops without a close frame. The second completes normally. The test records hook order: first failure evidence, second connect, one terminal success, one reservation settlement, one success request-log row.

```python
@pytest.mark.asyncio
async def test_no_close_frame_retry_settles_once_after_success(async_client, monkeypatch):
    first = _NoCloseAfterSendUpstreamWebSocket()
    second = _FakeBridgeUpstreamWebSocket()
    connects = await _install_bridge(async_client, monkeypatch, [first, second])
    response = await _post_chat(
        async_client,
        "preserve-serial",
        stream=True,
        headers={"X-Codex-LB-Zero-Event-Retry": "v=1; retries=1; initial-backoff-ms=0"},
    )
    assert response.status_code == 200
    assert len(connects) == 2
    assert first.sent_text == 1 and second.sent_text == 1
    assert response.text.count("data: [DONE]") == 1
    assert await _request_log_count(status="success") == 1
    assert await _request_log_count(status="error") == 0
```

- [ ] **Step 2: Run the test and verify it fails**

Run: `uv run pytest tests/integration/test_chat_zero_event_retry.py::test_no_close_frame_retry_settles_once_after_success -q`
Expected: FAIL because the current finalizer emits 502 and settles before any replacement.

- [ ] **Step 3: Implement the settlement gate**

In `websocket/mixin.py`, before the block that queues `response.failed`/EOF, releases the original reservation, or writes the error row:

```python
failure_kind = classify_zero_event_failure(
    close_origin=request_state.zero_event_close_origin,
    close_code=request_state.zero_event_close_code,
    error_message=error_message,
)
evidence = (
    ZeroEventAttemptEvidence(
        failure_kind=failure_kind,
        close_origin=request_state.zero_event_close_origin,
        close_code=request_state.zero_event_close_code,
        sent_unconfirmed=request_state.response_create_attempt_count > 0 and not request_state.accepted,
        application_event_seen=request_state.application_event_seen,
        downstream_business_yielded=False,
    )
    if failure_kind is not None
    else None
)
record_zero_event_evidence(evidence)
if evidence is not None and request_state.zero_event_retry_allowed:
    request_state.zero_event_pending_settlement = True
    return
```

The finalizer MUST check `zero_event_pending_settlement` before terminal publication, reservation release, and error-row write. The coordinator is the only component that clears the flag: retry continues, or final failure settles once.

- [ ] **Step 4: Run the ordering test**

Run: `uv run pytest tests/integration/test_chat_zero_event_retry.py::test_no_close_frame_retry_settles_once_after_success -q`
Expected: PASS.

- [ ] **Step 5: Commit task-owned files if commits are used**

```bash
git add app/modules/proxy/_service/websocket/mixin.py app/modules/proxy/_service/http_bridge/zero_event_recovery.py tests/integration/test_chat_zero_event_retry.py
git commit -m "feat: defer zero-event settlement until retry decision"
```

---

### Task 5: Add the CLB coordinator branch and identity preservation

**Files:**
- Modify: `app/modules/proxy/_service/http_bridge/chat_recovery.py`
- Modify: `app/modules/proxy/_service/http_bridge/streaming.py`
- Modify: `app/modules/proxy/_service/http_bridge/request_submit.py`
- Test: `tests/integration/test_chat_zero_event_retry.py`

**Interfaces:**
- Adds to `_ChatBridgeRecovery`: `zero_event_retry: ChatZeroEventRetry | None`, `zero_event_reconnects: int = 0`.
- Consumes: `ZeroEventRetryIdentity`, `take_zero_event_evidence`, `is_zero_event_retry_eligible`, `log_zero_event_decision`.

- [ ] **Step 1: Write failing identity and budget tests**

```python
@pytest.mark.asyncio
async def test_second_no_close_frame_does_not_create_third_send(async_client, monkeypatch):
    first = _NoCloseAfterSendUpstreamWebSocket()
    second = _NoCloseAfterSendUpstreamWebSocket()
    connects = await _install_bridge(async_client, monkeypatch, [first, second])
    response = await _post_chat(
        async_client,
        "preserve-serial",
        stream=True,
        headers={"X-Codex-LB-Zero-Event-Retry": "v=1; retries=1; initial-backoff-ms=0"},
    )
    assert len(connects) == 2
    assert response.status_code == 502
    assert await _request_log_count(status="error") == 1


@pytest.mark.asyncio
async def test_identity_mismatch_fails_closed(async_client, monkeypatch):
    from app.modules.proxy._service.http_bridge import zero_event_recovery

    first = _NoCloseAfterSendUpstreamWebSocket()
    second = _FakeBridgeUpstreamWebSocket()
    connects = await _install_bridge(async_client, monkeypatch, [first, second])
    monkeypatch.setattr(zero_event_recovery, "zero_event_identity_matches", lambda *_: False)
    response = await _post_chat(
        async_client,
        "preserve-serial",
        stream=True,
        headers={"X-Codex-LB-Zero-Event-Retry": "v=1; retries=1; initial-backoff-ms=0"},
    )
    assert len(connects) == 1
    assert response.status_code == 502
```

- [ ] **Step 2: Run the tests and verify they fail**

Run: `uv run pytest tests/integration/test_chat_zero_event_retry.py -q`
Expected: FAIL because no zero-event coordinator branch exists.

- [ ] **Step 3: Implement parsing, state, and coordinator branch**

In `streaming.py`, parse the new header at the Chat entry point, set `request_state.zero_event_retry_allowed = zero_event_retry is not None and zero_event_retry.max_retries > 0`, and pass `ChatZeroEventRetry` into `_stream_via_http_bridge`. In `chat_recovery.py`, add the two fields from the interface block. In `request_submit.py`, after final account/frame/cache selection, store:

```python
request_state.zero_event_identity = ZeroEventRetryIdentity(
    account_id=selected_account_id,
    lite_frame_digest=hashlib.sha256(final_lite_frame).hexdigest() if final_lite_frame else None,
    cache_identity=final_cache_identity,
)
```

`replacement_identity` is the `ZeroEventRetryIdentity` produced by `request_submit.py` for the candidate replacement. In `_stream_via_http_bridge`, after the existing pre-send and quota branches, add:

```python
evidence = take_zero_event_evidence()
if (
    chat_recovery is not None
    and chat_recovery.zero_event_retry is not None
    and chat_recovery.zero_event_reconnects < chat_recovery.zero_event_retry.max_retries
    and evidence is not None
    and is_zero_event_retry_eligible(
        evidence,
        budget_remaining=True,
        deadline_live=chat_recovery.deadline > clock_for(self).monotonic(),
        cancelled=False,
    )
    and zero_event_identity_matches(request_state.zero_event_identity, replacement_identity)
):
    chat_recovery.zero_event_reconnects += 1
    request_state.zero_event_pending_settlement = False
    log_zero_event_decision(
        request_id=request_id,
        attempt=chat_recovery.zero_event_reconnects,
        evidence=evidence,
        outcome="retried",
    )
    await scheduler_for(self).sleep(chat_recovery.zero_event_retry.delay(chat_recovery.zero_event_reconnects - 1))
    continue
log_zero_event_decision(
    request_id=request_id,
    attempt=chat_recovery.zero_event_reconnects if chat_recovery else 0,
    evidence=evidence,
    outcome="ineligible",
    stop_reason="identity_or_evidence_mismatch",
)
raise
```

Before `continue`, close and settle the failed physical attempt and verify `ZeroEventRetryIdentity` equality. Do not release the logical API-key reservation twice.

- [ ] **Step 4: Run the integration tests**

Run: `uv run pytest tests/integration/test_chat_zero_event_retry.py -q`
Expected: PASS.

- [ ] **Step 5: Commit task-owned files if commits are used**

```bash
git add app/modules/proxy/_service/http_bridge/chat_recovery.py app/modules/proxy/_service/http_bridge/streaming.py app/modules/proxy/_service/http_bridge/request_submit.py tests/integration/test_chat_zero_event_retry.py
git commit -m "feat: retry typed zero-event bridge failures once"
```

---

### Task 6: Add observability and final-outcome assertions

**Files:**
- Modify: `app/modules/proxy/_service/http_bridge/zero_event_recovery.py`
- Modify: `app/modules/proxy/_service/http_bridge/streaming.py`
- Test: `tests/integration/test_chat_zero_event_retry.py`

**Interfaces:**
- Consumes: `log_zero_event_decision`.
- Produces: one decision log and one final outcome log per logical request; one final request-log row.

- [ ] **Step 1: Add failing log-shape and request-row tests**

```python
@pytest.mark.asyncio
async def test_zero_event_retry_logs_typed_outcome(async_client, monkeypatch, caplog):
    first = _NoCloseAfterSendUpstreamWebSocket()
    second = _FakeBridgeUpstreamWebSocket()
    await _install_bridge(async_client, monkeypatch, [first, second])
    with caplog.at_level(logging.INFO, logger="app.modules.proxy.service"):
        response = await _post_chat(
            async_client,
            "preserve-serial",
            stream=True,
            headers={"X-Codex-LB-Zero-Event-Retry": "v=1; retries=1; initial-backoff-ms=0"},
        )
    assert response.status_code == 200
    records = [r for r in caplog.records if "chat_bridge_zero_event_retry" in r.message]
    assert any("failure_kind=no_close_frame" in r.message and "outcome=retried" in r.message for r in records)
    assert any("outcome=succeeded" in r.message for r in records)
    assert await _request_log_count(status="success") == 1
    assert await _request_log_count(status="error") == 0
```

- [ ] **Step 2: Run the test and verify it fails**

Run: `uv run pytest tests/integration/test_chat_zero_event_retry.py::test_zero_event_retry_logs_typed_outcome -q`
Expected: FAIL because outcome logging is incomplete.

- [ ] **Step 3: Emit final outcome logs**

On successful logical completion, call `log_zero_event_decision(..., outcome="succeeded")`. On exhaustion, cancellation, deadline, or ineligible stop, call it once with the matching outcome and stop reason. Keep the existing request-log finalizer as the only writer of the logical row.

- [ ] **Step 4: Run observability tests**

Run: `uv run pytest tests/integration/test_chat_zero_event_retry.py -q`
Expected: PASS.

- [ ] **Step 5: Commit task-owned files if commits are used**

```bash
git add app/modules/proxy/_service/http_bridge/zero_event_recovery.py app/modules/proxy/_service/http_bridge/streaming.py tests/integration/test_chat_zero_event_retry.py
git commit -m "feat: trace zero-event retry outcomes"
```

---

### Task 7: Add the DSH 0.2.0 plugin configuration and header

**Files:**
- Modify: `DSH/plugins/dsh-clb-recovery/src/index.mjs`
- Modify: `DSH/plugins/dsh-clb-recovery/tests/plugin.test.mjs`
- Modify: `DSH/plugins/dsh-clb-recovery/README.md`

**Interfaces:**
- Adds config: `zeroEventRetries` (integer 0..1, default 1 after acceptance), `zeroEventBackoffMs` (integer 1..10000, default 1000).
- Sends: `X-Codex-LB-Zero-Event-Retry: v=1; retries=N; initial-backoff-ms=M` only when N>0.

- [ ] **Step 1: Update the plugin test setup and add failing header tests**

```javascript
function setup(initial={maxRetries:5,backoffMs:500,zeroEventRetries:1,zeroEventBackoffMs:1000}) {
  const state={...initial}
  const handlers=new Map()
  const ctx={on(event,fn,options) {assert.ok(!handlers.has(event));handlers.set(event,{fn,options})},
    get llm(){assert.fail('plugin must never register an adapter')},
    effect(){assert.fail('plugin owns no adapter lifecycle')}}
  apply(ctx,{maxRetries:{get:()=>state.maxRetries},backoffMs:{get:()=>state.backoffMs},
    zeroEventRetries:{get:()=>state.zeroEventRetries},zeroEventBackoffMs:{get:()=>state.zeroEventBackoffMs}})
  return {handlers,state}
}

test('zero-event retry is opt-in and defaults to one after acceptance',()=>{
  const {handlers,state}=setup()
  const hook=handlers.get('llm-pi-ai/request-headers').fn
  const request={provider:'clb',model:'fixture'}
  const original=new Headers({'x-existing':'keep'})
  const a=hook(request,original,()=>original)
  assert.equal(a.get('x-codex-lb-pre-dispatch-retry'),'v=1; retries=5; initial-backoff-ms=500')
  assert.equal(a.get('x-codex-lb-zero-event-retry'),'v=1; retries=1; initial-backoff-ms=1000')
  assert.equal(a.has('x-codex-lb-dispatch-recovery'),false)
  state.zeroEventRetries=0
  const b=hook(request,original,()=>original)
  assert.equal(b.has('x-codex-lb-zero-event-retry'),false)
})
```

- [ ] **Step 2: Run the plugin test and verify it fails**

Run from `DSH/plugins/dsh-clb-recovery`: `npm test -- --test-name-pattern="zero-event"`
Expected: FAIL because the config and header are missing.

- [ ] **Step 3: Implement config and header while retaining the host fence**

```javascript
const zeroEventRetryHeader = 'x-codex-lb-zero-event-retry'

export const Config = z.object({
  maxRetries: z.number().step(1).min(0).max(5).default(5).description('Additional CLB attempts only when the gateway proves the request was not dispatched; 0 disables them.').volatile(),
  backoffMs: z.number().step(1).min(1).max(10_000).default(500).description('Initial CLB exponential retry delay in milliseconds; gateway cap 10 seconds.').volatile(),
  zeroEventRetries: z.number().step(1).min(0).max(1).default(1).description('One CLB-owned replacement for typed zero-event stream failures; 0 disables it.').volatile(),
  zeroEventBackoffMs: z.number().step(1).min(1).max(10_000).default(1000).description('Initial delay before the zero-event replacement.').volatile(),
})
```

In the request-headers hook, after setting the existing pre-dispatch header:

```javascript
if (config.zeroEventRetries.get() > 0) {
  result.set(zeroEventRetryHeader, 'v=1; retries=' + config.zeroEventRetries.get() + '; initial-backoff-ms=' + config.zeroEventBackoffMs.get())
} else {
  result.delete(zeroEventRetryHeader)
}
```

Do not change `agent/request-error` or `agent/request` fencing.

- [ ] **Step 4: Run the full plugin suite**

Run: `npm test`
Expected: PASS.

- [ ] **Step 5: Update README and commit task-owned files if commits are used**

Document the two typed categories, N=1 bound, duplicate generation/billing risk, acceptance-gated default, and 0-disable behavior.

```bash
git add src/index.mjs tests/plugin.test.mjs README.md
git commit -m "feat: opt DSH into zero-event stream retry"
```

---

### Task 8: Joint end-to-end acceptance and full validation

**Files:**
- Create/Extend: `tests/integration/test_chat_zero_event_retry.py`
- Extend: `DSH/plugins/dsh-clb-recovery/tests/run-stock-clb-joint.mjs`
- Validate: `openspec/changes/add-zero-event-stream-retry/tasks.md`

**Interfaces:**
- Consumes: all prior tasks.
- Produces: isolated acceptance evidence for the real no-close-frame Lite shape and negative cases.

- [ ] **Step 1: Add the real-shape end-to-end test**

Use `preserve-serial` and the existing Lite-capable model fixture. First upstream connection: accept `response.create`, send no application event, then close TCP without a close frame. Second connection: emit `response.created`, one output-text delta, and `response.completed`.

Assertions: two upstream sends, one downstream `[DONE]`, one success request-log row, zero error rows, and logs with `failure_kind=no_close_frame`.

- [ ] **Step 2: Add negative end-to-end cases**

- Reasoning or text event before no-close-frame: one send, no retry.
- Any downstream business block before failure: one send, no retry.
- Only SSE keepalive comments before eligible no-close-frame: retry allowed.
- Generic 502/503, local watchdog 1011, unknown close: one send, no retry.
- Account/Lite-frame/cache mismatch: fail closed.

- [ ] **Step 3: Extend the stock DSH joint script**

Run the packaged 0.2.0 plugin against the isolated CLB fixture. Assert the new header is present with N=1 by default, absent when set to 0, the legacy header remains absent, and the host fence still blocks a second agent request.

- [ ] **Step 4: Run CLB validation**

```bash
uv run pytest tests/unit/test_dispatch_recovery.py tests/unit/test_zero_event_recovery.py tests/integration/test_chat_zero_event_retry.py tests/integration/test_chat_pre_dispatch_retry.py tests/integration/test_chat_bridge_request_recovery.py -q
uv run ruff check .
uv run ruff format --check .
uv run ty check
python scripts/check_proxy_architecture.py
python scripts/check_cancellation_safety.py
python scripts/check_proxy_timing_seams.py
python scripts/check_settings_tiers.py
npx --yes @fission-ai/openspec@1.11.0 validate add-zero-event-stream-retry --strict --no-interactive
npx --yes @fission-ai/openspec@1.11.0 validate --specs --no-interactive
```

Expected: all targeted tests and guards pass; OpenSpec change valid; 67/67 capability specs pass.

- [ ] **Step 5: Run DSH plugin validation**

```bash
cd DSH/plugins/dsh-clb-recovery
npm test
node --test tests/stock-in-place.test.mjs
```

Expected: PASS. Run `tests/run-stock-clb-joint.mjs` only in its isolated fixture environment.

- [ ] **Step 6: Update the OpenSpec task checklist and record acceptance**

Mark only tasks proven by the commands above. Record the isolated real-stream result, negative-case results, and the fact that no online service was changed.

- [ ] **Step 7: Commit task-owned files if commits are used**

```bash
git add tests/integration/test_chat_zero_event_retry.py openspec/changes/add-zero-event-stream-retry/tasks.md
git commit -m "test: accept zero-event stream retry end to end"
```

---

## Self-Review

- Spec coverage: Tasks 1–2 implement the protocol and typed predicate; Task 3 implements application-event and close provenance; Task 4 implements pre-settlement evidence; Task 5 implements N=1 coordinator behavior and identity preservation; Task 6 implements observability and one logical row; Task 7 implements the DSH 0.2.0 default-on configuration; Task 8 proves the real shape and negatives.
- Placeholder scan: no TBD/TODO steps; every task names files, interfaces, tests, commands, and expected outcomes.
- Type consistency: `ChatZeroEventRetry`, `ZeroEventFailureKind`, `ZeroEventAttemptEvidence`, `ZeroEventRetryIdentity`, `application_event_seen`, `downstream_business_yielded`, and `zero_event_pending_settlement` use the same names across all tasks.
