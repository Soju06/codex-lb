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
