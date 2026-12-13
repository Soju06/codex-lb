## Why

An admitted HTTP-bridge Responses stream currently stores upstream events in an unbounded in-memory queue. A paused or slow downstream SSE consumer therefore lets an otherwise bounded request retain every unread event and can exhaust proxy-worker memory.

## What Changes

- Bound each HTTP-bridge request's live downstream event queue with an internal capacity.
- Apply a fixed process-wide byte budget to retained live-event payloads so many
  concurrent sessions cannot multiply the per-queue envelope into worker OOM.
- Publish live events synchronously on the shared reader. When the per-request
  retained-byte cap rejects an event, revoke that queue, preserve its prefix
  and publish one failure followed by EOS. The reader continues with siblings.
- When the process budget is exhausted, fail closed for that queue and record the
  pressure without adding an operator-configurable memory setting. An attached
  stream receives one explicit upstream-unavailable terminal result. A delayed
  live generator whose queue is still owned must receive the selected terminal
  failure and end marker after liveness revocation; only an explicitly detached
  or otherwise ownerless queue may be discarded after terminal bookkeeping.
- Use the normal native WebSocket transport selection for bridge sessions.
- Preserve ordered event delivery for attached consumers, terminal settlement,
  durable spool/replay, disconnect cleanup, and paced-consumer behavior.
- Add deterministic integration coverage for paused, resumed, and paced consumers without adding a user setting.
- Route queue tasks, deadline reads, and same-task read timeouts through the
  clock and scheduler introduced by upstream's lifecycle simulation work.
## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `responses-api-compat`: Require bounded live HTTP-bridge event buffering and nonblocking publication while preserving delivery and lifecycle contracts.
- `proxy-architecture`: Require explicit clock and scheduler propagation for
  the bounded queue's lifecycle helpers, without new raw-timing allowances.

## Impact

- Affected code: HTTP-bridge request preparation, upstream event publication, streaming, shared request state, and
  websocket lifecycle handling in `app/modules/proxy/_service/http_bridge/request_submit.py`,
  `app/modules/proxy/_service/http_bridge/upstream_events.py`,
  `app/modules/proxy/_service/http_bridge/streaming.py`,
  `app/modules/proxy/_service/support.py`, and
  `app/modules/proxy/_service/websocket/mixin.py`.
- Affected tests and fixture boundary: `tests/conftest.py`,
  `tests/integration/test_http_responses_bridge.py`, `tests/unit/test_proxy_http_bridge.py`,
  `tests/unit/test_http_bridge_abort_eos.py`, `tests/unit/test_http_bridge_cancel_drain.py`, and
  `tests/unit/test_http_bridge_terminal_delivery.py`.
- Affected contract: `openspec/specs/responses-api-compat/spec.md` through a change delta.
- No API, setting, dependency, migration, dashboard, wire-format, or durable-storage change.
