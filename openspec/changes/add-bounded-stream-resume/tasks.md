## 1. Stock host feasibility probe

- [x] 1.1 Identify the real stock `agent/request-error` retry contract and the always-active event that proves complete tool-call delivery or scheduling handoff.
- [x] 1.2 Prove in an isolated stock rc.3 host that a retried attempt discards partial text, reasoning, and tool-call chunks.
- [x] 1.3 Prove the observer is active from attempt start; unavailable, late-attached, or missed observation must fail closed. If no trustworthy witness exists, stop and keep the feature disabled.

Evidence: unmodified stock rc.3 demonstrated clean same-step retry for three partial shapes; the live post-assembly tool witness precedes a same-attempt error and fails closed on missing, late, or missed coverage. A separate test-only adapter preserved the three structured terminal codes. Production integration, combined send bounds, and enablement are not part of this gate.

## 2. CLB typed transport terminals

- [x] 2.1 Add exact public codes `websocket_service_restart`, `websocket_no_close_frame`, and `websocket_closed_before_completed_1000`; preserve `websocket_connection_limit_reached`.
- [x] 2.2 Map trusted 1012 service-restart, no-close-frame, and peer close-1000-before-completed evidence to the new codes; reject local watchdog, unknown provenance, generic 502/503, substring matches, and deterministic invalid-schema/function-parameter payloads.
- [x] 2.3 Verify CLB retires the old socket and the replacement request opens a fresh connection without SSE concatenation.

## 3. Trusted adapter and DSH one-shot stream-resume permit

- [x] 3.1 Add a plugin-owned single-route `clb` adapter that preserves exact structured terminal codes and retains header waterfall, attribution, Chat semantics, cancellation, and the host fence; reject duplicate ownership.
- [x] 3.2 Add plugin state keyed by agent/turn/step/signal with one controlled re-entry.
- [x] 3.3 Arm only for the four trusted typed terminals and confirmed absence of complete-tool delivery/handoff.
- [ ] 3.4 Set zero-event allowance to 0 on the controlled replacement HTTP request.
- [ ] 3.5 Keep the existing fence, pre-dispatch header, other providers, other requests, cancellation, and second-terminal behavior unchanged.

## 4. Quota continuity retry

- [ ] 4.1 Evaluate the remaining eligible pool before returning `account_quota_continuity_blocked`.
- [ ] 4.2 Retry through the existing quota switch/rebind path when another eligible account exists and continuity can be safely re-established.
- [ ] 4.3 Preserve the block for whole-pool exhaustion or no safe alternative; add tests for all three cases.

## 5. Stock and CLB isolation tests

- [ ] 5.1 Partial text, reasoning, tool-call, and lifecycle-only attempts each recover through a clean second attempt for all four typed terminals.
- [ ] 5.2 Complete tool delivery/handoff race, observer uncertainty, cancellation, second terminal, other request, and other provider do not dispatch again.
- [ ] 5.3 Combined zero-event then stream-resume sequence without quota rejection/account switching has at most three physical sends and no fourth.
- [ ] 5.4 Quota tests cover viable alternative retry, whole-pool exhaustion, and unsafe continuity.

## 6. Configuration and documentation

- [ ] 6.1 Add `streamResumeRetries` (0..1, default 0 until acceptance then 1) and `streamResumeBackoffMs` (0..10000, default 500).
- [ ] 6.2 Update the client panel and README with typed terminals, partial-output behavior, complete-tool boundary, observer fail-closed rule, quota policy, and 0-disable option.
- [ ] 6.3 Keep zero-event headers, budget, and host fence unchanged except for the controlled replacement request.

## 7. Verification

- [ ] 7.1 Run plugin unit tests and stock isolated-host tests.
- [ ] 7.2 Run CLB typed-terminal, connection-expiration, quota, and zero-event regression suites.
- [ ] 7.3 Validate this OpenSpec change strictly and validate all capability specs.
- [ ] 7.4 Perform final whole-branch review and record acceptance evidence; do not deploy or restart the active service from this change alone.
