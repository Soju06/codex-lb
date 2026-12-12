# Tasks

## 1. In-flight byte budget

- [x] 1.1 Add `_ResponseCreateInFlightBudget`, `_ResponseCreateInFlightLease`,
  `_estimate_response_create_bytes`, `_acquire_response_create_in_flight_bytes`
  and `_response_create_in_flight_budget_error` in `app/core/clients/proxy.py`;
  fixed budget `RESPONSE_CREATE_IN_FLIGHT_MAX_BYTES` = 4 x
  `UPSTREAM_RESPONSE_CREATE_MAX_BYTES`.
- [x] 1.2 Enforce the budget in `_stream_responses_via_websocket`: acquire
  before prepare, adjust to the exact size after prepare, release on connect
  failure and in the stream cleanup `finally`.
- [x] 1.3 `_prepare_websocket_response_create_payload` returns
  `(payload, payload_size)`.
- [x] 1.4 Register `response_create_bytes_budget_exceeded` in
  `LOCAL_OVERLOAD_CODES` (`app/core/resilience/overload.py`) so the 429
  surfaces with `Retry-After`.

## 2. Verification

- [x] 2.1 Unit tests (`tests/unit/test_proxy_utils.py`): estimator exactness
  for ASCII payloads, budget acquire/adjust/release, 429 rejection before
  connect, exact-size accounting during a stream, release on connect failure,
  second request rejected while the first is in flight; negative control
  (all 6 fail with the fix stashed).
- [x] 2.2 Focused + neighbour suites, ruff, `ty`, proxy architecture /
  cancellation-safety / timing-seam / settings-tier guards.
- [ ] 2.3 Strict OpenSpec validation (`openspec validate --specs`) — could not
  run locally: the CLI is not installed in this environment; CI runs it.

## 3. CodeRabbit review follow-up (PR #2792, 2026-12-07)

- [x] 3.1 Estimator counts `ensure_ascii` escaping exactly (non-ASCII,
  quotes, backslashes, control characters, DEL) for string values and dict
  keys; exactness test extended with escaping probes.
- [x] 3.2 Lease released synchronously on every exit: `except BaseException`
  on both connect branches (cancellation) and release-first in the stream
  cleanup `finally`; regression tests for cancel-during-connect and
  cleanup-raises.
- [x] 3.3 Transport sizing in `_stream_responses_with_session` uses the exact
  estimator instead of serializing the full payload, so refused requests pay
  no pre-admission copy; transport selection unchanged.
- [x] 3.4 Pre-slimming rejection declared intentional in the spec; the 429
  for a single request over the total budget tells the client to reduce the
  request instead of retrying it unchanged.
- [x] 3.5 Rejection test spies on `_prepare_websocket_response_create_payload`
  and asserts a refused request never prepares; admitted-stream test asserts
  preparation still happens.

## 4. CodeRabbit review follow-up, round 2 (PR #2792, 2026-12-07)

- [x] 4.1 Estimator counts ordinary ASCII runs with C-level scanning
  (`_JSON_SAFE_ASCII_RUN`) instead of a per-character Python loop; exactness
  test extended with a ~1 MiB base64 payload.
- [x] 4.2 HTTP bridge path explicitly excluded from this budget in the spec:
  bridge sends are bounded per session/per account and bypass the bridge
  over the transport budget; a process-wide bridge byte lease needs a
  lease-lifetime design across durable replay, retry, and session handoff
  (follow-up work, not this change).
- [x] 4.3 Upstream-payload trace serialization for the websocket path moved
  inside the reservation scope: the outer function no longer serializes
  the websocket payload upfront for tracing; the websocket generator logs
  the payload after admission. Regression tests at the `stream_responses`
  level for refused (no payload trace) and admitted (payload traced).
- [x] 4.4 The websocket loop wraps `_stream_responses_via_websocket` in
  `contextlib.aclosing`, so closing the outer stream closes the inner
  generator — and frees its byte reservation — synchronously; regression
  test closes the stream mid-flight and asserts the budget is 0 on return.

## 5. CodeRabbit review follow-up, round 3 (PR #2792, 2026-12-07)

- [x] 5.1 The estimator traverses unsafe spans by index instead of slicing
  them, so a large non-ASCII prefix is never copied before admission;
  exactness test extended with a long astral prefix.
- [x] 5.2 The upstream-payload trace runs inside the `try` that releases
  the byte lease, so a trace failure releases synchronously instead of
  holding the reservation until garbage collection; regression test
  captures the lease and asserts it is released.
- [x] 5.3 The spec states the budget applies only when the selected
  upstream transport is websocket; under auto transport an oversized
  request selects HTTP and never enters the budgeted path (covered by
  `test_resolve_stream_transport_uses_http_for_large_auto_payload`).
- [x] 5.4 The websocket `send_json` path uses the same compact
  serialization the budget measures (`dumps=_compact_json_dumps`), so
  the ledger no longer undercounts the bytes actually sent; regression
  test asserts the recorded wire text equals the compact dump.

## 6. CodeRabbit review follow-up, round 4 (PR #2792, 2026-12-12)

- [x] 6.1 Retain at least the unslimmed reservation until stream exit while
  `payload_dict` / `http_payload_dict` / `websocket_payload_dict` still hold
  original payload references (`max(bytes_lease.held_bytes, payload_size)`);
  regression test verifies an overlapping forced-websocket request is refused
  while a slimmed stream is in flight.
- [x] 6.2 Harden budget/release tests: retain the lease reference through
  connect-failure assertions, race `parked.wait()` against early task exit and
  join in `finally`, cancel/join the connect-cancel task in `finally`, record
  zero balance at the start of socket cleanup and probe release, and spy on
  `json.dumps` to verify zero serialization calls on refused traced requests.
