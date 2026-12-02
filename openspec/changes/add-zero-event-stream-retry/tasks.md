## 1. OpenSpec and protocol

- [x] 1.1 Revalidate the final aligned change with `openspec validate add-zero-event-stream-retry --strict` and `openspec validate --specs` (67/67 passed).
- [x] 1.2 Add the new header constant, grammar, N=0..1 bounds, and dataclass to `app/core/openai/dispatch_recovery.py` without changing v1 evidence semantics.
- [x] 1.3 Add parser tests for missing, duplicate, malformed, boundary, and valid values.

## 2. Typed evidence and eligibility

- [x] 2.1 Extend `_ChatBridgeRecovery` with a separate N=1 budget, backoff state, and attempt counter.
- [x] 2.2 Add typed physical-attempt evidence for `peer_1011` and `no_close_frame`, including `close_origin`, `close_code`, `sent_unconfirmed`, monotonic `application_event_seen`, and downstream business-yield state.
- [x] 2.3 Add a pure eligibility helper; generic 502/503, local watchdog, unknown provenance, any application event, or any business yield is ineligible.
- [x] 2.4 Cover every eligibility branch, keepalive comments, and cancellation in unit tests; cover buffered reasoning, event-before-retry, and downstream-yield-before-retry on the real Chat integration path; retain the finalizer's post-cleanup live-witness recheck. A concurrent cleanup-window parser-event race is unreachable: the same upstream reader parses events and finalizes the failed attempt, and every matched application event marks `application_event_seen` before Chat downstream consumption.

## 3. Finalizer and bridge lifecycle integration

- [x] 3.1 Thread the parsed opt-in from the Chat streaming entry point into `_stream_via_http_bridge`.
- [x] 3.2 Expose typed physical-attempt evidence before `response.failed`/EOF publication, reservation release, and logical error-row write; assert ordering in tests.
- [x] 3.3 Add the eligible post-send branch without changing pre-dispatch, quota, or reader-recovery precedence; cap the new branch at one replacement.
- [x] 3.4 Close and settle the failed physical attempt before replacement; prove reservation release/transfer exactly once.
- [x] 3.5 Reuse the actual sending account, final Lite frame, and final cache identity; fail closed on any mismatch.
- [x] 3.6 Enforce the original deadline and separate budgets; stop on cancellation or exhausted budget.
- [x] 3.7 Add integration tests for success after retry, second failure, event-before-retry, yield-before-retry, identity mismatch, and cleanup failures.

## 4. Observability

- [x] 4.1 Add structured decision/outcome logs with the bounded field set in the design.
- [x] 4.2 Add log-shape tests and validate the `proxy-runtime-observability` delta.
- [x] 4.3 Verify successful logical requests do not persist an intermediate error row and produce one final request record.

## 5. Companion DSH 0.2.0 plugin

- [x] 5.1 Add `zeroEventRetries` (0..1, default 1 after acceptance) and `zeroEventBackoffMs` (default 1000).
- [x] 5.2 Send `X-Codex-LB-Zero-Event-Retry` only when enabled; retain the current `X-Codex-LB-Pre-Dispatch-Retry` and host request-error fence; do not restore the legacy header or transport probe.
- [x] 5.3 Update plugin README with the two typed categories, duplicate-generation/billing trade-off, default-on acceptance gate, and 0-disable behavior.
- [x] 5.4 Add plugin tests for header scope, config validation, default values, 0-disable omission, and unchanged host fencing.

## 6. Joint verification and rollout

- [x] 6.1 Add a joint end-to-end test using the real shape: sent Lite request, no close frame, no application event, then one successful replacement with one final result/request record.
- [x] 6.2 Add negative end-to-end cases for business events, unknown/local closes, generic 502/503, heartbeat-only streams, and identity mismatch.
- [x] 6.3 Run targeted CLB tests, `ruff`, type checks, architecture/cancellation/timing checks, and OpenSpec validation. Repository-wide Ruff/format/type/architecture/timing/settings gates were run and remain failing on the Task 8 baseline; cancellation safety and OpenSpec (67/67 specs) passed. Evidence: Task 8 report.
- [x] 6.4 Run the DSH plugin suite and stock 0.2.0 in-place compatibility tests.
- [x] 6.5 Perform isolated real-stream acceptance before enabling the local default; record rollback values and do not deploy by restarting the active service from this change alone.

### Isolated acceptance evidence

- Stock DSH loaded the packed 0.2.0 plugin with default `retries=1; initial-backoff-ms=1000`. One Chat POST resulted in two same-account, byte-identical upstream Lite sends and one downstream `[DONE]`. The first socket was aborted without a close frame or an application event. CLB logged `failure_kind=no_close_frame` and persisted one success row and zero error rows.
- The default also recovered when only an SSE comment had reached downstream before the abort. Setting `zeroEventRetries: 0` omitted the new header and gave one send with one terminal error; the legacy header was absent in both modes. An injected host retry re-entered the same agent request hook but the fence blocked a second POST. The text-only joint cases executed no tool; the added tool positive control executed exactly one valid `working_directory` call after recovery, with one result in live events and the persisted journal.
- Reasoning and visible text, generic 502/503 errors, local watchdog 1011, and unknown close provenance did not replay. Changing any identity component (account, Lite frame digest, cache identity) failed closed before a second send.
- Rollback: set the DSH plugin's `zeroEventRetries` to `0`; CLB requests without the new header are unchanged. No active service was restarted or modified. Item 6.3 was executed: repository-wide Ruff, type, architecture, timing-seam, and settings-tier checks were already failing on the Task 8 baseline; cancellation safety and OpenSpec (67/67 specs) passed.
