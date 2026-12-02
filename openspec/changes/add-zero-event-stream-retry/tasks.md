## 1. OpenSpec and protocol

- [x] 1.1 Revalidate the final aligned change with `openspec validate add-zero-event-stream-retry --strict` and `openspec validate --specs` (67/67 passed).
- [ ] 1.2 Add the new header constant, grammar, N=0..1 bounds, and dataclass to `app/core/openai/dispatch_recovery.py` without changing v1 evidence semantics.
- [ ] 1.3 Add parser tests for missing, duplicate, malformed, boundary, and valid values.

## 2. Typed evidence and eligibility

- [ ] 2.1 Extend `_ChatBridgeRecovery` with a separate N=1 budget, backoff state, and attempt counter.
- [ ] 2.2 Add typed physical-attempt evidence for `peer_1011` and `no_close_frame`, including `close_origin`, `close_code`, `sent_unconfirmed`, monotonic `application_event_seen`, and downstream business-yield state.
- [ ] 2.3 Add a pure eligibility helper; generic 502/503, local watchdog, unknown provenance, any application event, or any business yield is ineligible.
- [ ] 2.4 Add unit tests for every eligibility branch, SSE keepalive comments, buffered reasoning, event/yield races, and cancellation.

## 3. Finalizer and bridge lifecycle integration

- [ ] 3.1 Thread the parsed opt-in from the Chat streaming entry point into `_stream_via_http_bridge`.
- [ ] 3.2 Expose typed physical-attempt evidence before `response.failed`/EOF publication, reservation release, and logical error-row write; assert ordering in tests.
- [ ] 3.3 Add the eligible post-send branch without changing pre-dispatch, quota, or reader-recovery precedence; cap the new branch at one replacement.
- [ ] 3.4 Close and settle the failed physical attempt before replacement; prove reservation release/transfer exactly once.
- [ ] 3.5 Reuse the actual sending account, final Lite frame, and final cache identity; fail closed on any mismatch.
- [ ] 3.6 Enforce the original deadline and separate budgets; stop on cancellation or exhausted budget.
- [ ] 3.7 Add integration tests for success after retry, second failure, event-before-retry, yield-before-retry, identity mismatch, and cleanup failures.

## 4. Observability

- [ ] 4.1 Add structured decision/outcome logs with the bounded field set in the design.
- [ ] 4.2 Add log-shape tests and validate the `proxy-runtime-observability` delta.
- [ ] 4.3 Verify successful logical requests do not persist an intermediate error row and produce one final request record.

## 5. Companion DSH 0.2.0 plugin

- [ ] 5.1 Add `zeroEventRetries` (0..1, default 1 after acceptance) and `zeroEventBackoffMs` (default 1000).
- [ ] 5.2 Send `X-Codex-LB-Zero-Event-Retry` only when enabled; retain the current `X-Codex-LB-Pre-Dispatch-Retry` and host request-error fence; do not restore the legacy header or transport probe.
- [ ] 5.3 Update plugin README with the two typed categories, duplicate-generation/billing trade-off, default-on acceptance gate, and 0-disable behavior.
- [ ] 5.4 Add plugin tests for header scope, config validation, default values, 0-disable omission, and unchanged host fencing.

## 6. Joint verification and rollout

- [ ] 6.1 Add a joint end-to-end test using the real shape: sent Lite request, no close frame, no application event, then one successful replacement with one final result/request record.
- [ ] 6.2 Add negative end-to-end cases for business events, unknown/local closes, generic 502/503, heartbeat-only streams, and identity mismatch.
- [ ] 6.3 Run targeted CLB tests, `ruff`, type checks, architecture/cancellation/timing checks, and OpenSpec validation.
- [ ] 6.4 Run the DSH plugin suite and stock 0.2.0 in-place compatibility tests.
- [ ] 6.5 Perform isolated real-stream acceptance before enabling the local default; record rollback values and do not deploy by restarting the active service from this change alone.
