## 1. Stock host feasibility probe

- [ ] 1.1 Identify the real stock `agent/request-error` retry contract and the host event that proves complete tool-call delivery or scheduling handoff.
- [ ] 1.2 Prove in an isolated stock host that a retried attempt discards partial text, reasoning, and tool-call chunks.
- [ ] 1.3 If no trustworthy complete-tool witness exists, stop and keep the feature disabled; record the missing observation point.

## 2. One-shot permit and exact terminal gate

- [ ] 2.1 Add plugin state keyed by agent/turn/step/signal with a single controlled re-entry.
- [ ] 2.2 Arm only for trusted `websocket_connection_limit_reached`; reject substrings, generic 502, local watchdog, and zero-event errors.
- [ ] 2.3 Allow retry only when no complete tool-call delivery/handoff witness is present.

## 3. Stock isolation tests

- [ ] 3.1 Partial text, reasoning, and tool-call attempts each recover through a clean second attempt.
- [ ] 3.2 Complete tool delivery/execution-handoff race does not retry.
- [ ] 3.3 Cancellation and second same-code terminal do not dispatch again.
- [ ] 3.4 Another request in the same session and other providers remain unaffected.
- [ ] 3.5 CLB retires the expired socket and the replacement opens a fresh connection.

## 4. Configuration and documentation

- [ ] 4.1 Add `connectionRetryLimit` (0..1, default 1 after acceptance) and backoff configuration.
- [ ] 4.2 Update plugin README with the exact terminal, partial-output behavior, complete-tool boundary, and 0-disable option.
- [ ] 4.3 Keep zero-event headers, budget, and host fence unchanged for all other cases.

## 5. Verification

- [ ] 5.1 Run plugin unit tests and stock isolated-host tests.
- [ ] 5.2 Run CLB connection-expiration and zero-event regression suites.
- [ ] 5.3 Validate this OpenSpec change strictly and validate all capability specs.
- [ ] 5.4 Record acceptance evidence; do not deploy or restart the active service from this change alone.
