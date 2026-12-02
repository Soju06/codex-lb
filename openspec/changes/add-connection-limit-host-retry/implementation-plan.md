# Implementation Plan: connection-limit host retry

**Spec:** `openspec/changes/add-connection-limit-host-retry/`  
**Branch:** `feat/zero-event-stream-retry`  
**Execution:** subagent-driven, isolated plugin worktree, TDD, independent review per task  
**Hard gate:** Task 1 must prove a trustworthy always-active complete-tool delivery witness and clean attempt reset in the stock rc.3 host. If either cannot be proven, stop before implementation and keep the feature disabled.

## Global constraints

- Exact typed terminal only: `websocket_connection_limit_reached`.
- One DSH host retry keyed by the same `agent`, `turn`, `step`, and `signal`.
- Partial text/reasoning/tool-call chunks are eligible only after stock proof that the new attempt discards them.
- Complete tool-call delivery or scheduling handoff blocks retry.
- Observer unavailable, late-attached, or missed means unknown and fails closed.
- Replacement HTTP request sets zero-event allowance to 0.
- Combined failure sequence without quota rejection/account switching: original send plus at most two recovery sends. Existing quota paths remain unchanged.
- No CLB mid-stream SSE concatenation.
- Zero-event Task 7/8 and its standalone contract remain unchanged.
- No database migration, push, deployment, or active-service restart.

## Task 1 — Stock host feasibility probe

**Goal:** Prove the host primitives required for a safe narrow retry.

**Files**
- `tests/stock-rc3-host-probe.mjs`
- `tests/stock-connection-limit-probe.mjs` (new)
- `tests/stock-rc3-runtime.mjs` only if a reusable probe helper is needed

**Steps**
1. Extend the isolated stock probe to emit a synthetic first attempt containing partial text, reasoning, and tool-call chunks, then a typed `websocket_connection_limit_reached` error through the real `agent/request-error` path.
2. Record the real host retry result and the second `agent/request` entry.
3. Inspect the persisted journal and SDK events to prove the second attempt starts cleanly and the partial blocks are absent from the final assistant message.
4. Identify the host event that proves a complete tool call was delivered or handed off for execution. Record its exact name and timing.
5. Prove the observer can be installed before the first attempt and remains active through completion; otherwise record the missing observation point.

**Acceptance**
- Stock host returns `{kind:'retry'}` and enters `agent/request` twice for the same step.
- Final assistant message contains only the second attempt's content.
- Complete-tool delivery/handoff witness is named and proven always-active.
- If any proof fails, write `task-1-report.md` with the failed assumption and stop; do not implement default-on behavior.

## Task 2 — One-shot permit and exact terminal gate

**Goal:** Add the plugin-owned permit without weakening the existing fence.

**Files**
- `src/index.mjs`
- `tests/plugin.test.mjs`

**Steps**
1. Add tests for a same-`agent/turn/step/signal` permit that allows exactly one controlled `agent/request` re-entry.
2. Add tests that a second re-entry, different request, different provider, cancelled signal, or consumed permit remains blocked.
3. Add a typed terminal classifier that accepts only `websocket_connection_limit_reached` from the trusted CLB error path; reject message substrings and generic 502.
4. Gate `agent/request-error` on the permit, exact terminal, active observer, and confirmed absence of complete-tool delivery.
5. Keep the existing pre-dispatch retry header and fence behavior unchanged for all other cases.

**Acceptance**
- Unit tests prove one controlled re-entry and all isolation cases.
- No generic lookalike error can arm the permit.
- Missing observer state fails closed.

## Task 3 — Replacement request disables zero-event allowance

**Goal:** Bound the combined recovery sequence.

**Files**
- `src/index.mjs`
- `tests/plugin.test.mjs`
- `tests/stock-in-place.test.mjs`

**Steps**
1. Mark the single permitted host retry in request-local plugin state.
2. In `llm-pi-ai/request-headers`, emit the normal zero-event header for the first request and `retries=0` for the controlled replacement request.
3. Add a stock test where the first HTTP request uses its zero-event retry and the replacement HTTP request carries `retries=0`.
4. Assert the failure sequence without quota rejection/account switching has at most three physical sends and never a fourth.

**Acceptance**
- First request header is unchanged.
- Replacement request header is exactly `v=1; retries=0; initial-backoff-ms=<configured>`.
- Combined sequence is bounded; standalone zero-event tests remain green.

## Task 4 — Stock partial-attempt recovery tests

**Goal:** Prove clean continuation for each partial output shape.

**Files**
- `tests/stock-connection-limit.test.mjs` (new)
- `tests/stock-rc3-host-probe.mjs`
- `tests/stock-rc3-runtime.mjs` if shared fixture support is needed

**Steps**
1. Add a fixture that streams partial text, then terminates with the exact typed connection-limit error; the second request returns a normal completion.
2. Repeat for partial reasoning and partial tool-call chunks.
3. Assert two HTTP requests, one host retry, one final assistant message, and no partial blocks in the final message.
4. Assert CLB-facing request identity is preserved and the replacement opens a fresh request.

**Acceptance**
- All three partial shapes recover through a clean second attempt.
- No incomplete tool call is executed.
- Evidence files show the exact terminal and two request entries.

## Task 5 — Stock negative and race tests

**Goal:** Prove the hard stops and isolation.

**Files**
- `tests/stock-connection-limit.test.mjs`
- `tests/stock-rc3-host-probe.mjs`

**Steps**
1. Complete tool-call delivery/handoff race: inject the trusted witness before the terminal and assert no retry.
2. Observer unavailable/late/missed: assert no retry.
3. Cancellation before re-entry: assert no second HTTP request.
4. Second same-code terminal after the one retry: assert no third HTTP request.
5. Another request in the same session and another provider: assert normal behavior and no permit leakage.
6. Generic 502, message substring, local watchdog, and zero-event errors: assert no connection-limit permit.

**Acceptance**
- Every negative case dispatches no extra request.
- Race test uses the real host witness identified in Task 1, not a journal inference.

## Task 6 — Configuration, client panel, and documentation

**Goal:** Expose the accepted behavior with a 0-disable option.

**Files**
- `src/index.mjs`
- `src/client.js`
- `tests/plugin.test.mjs`
- `tests/client.test.mjs`
- `README.md`

**Steps**
1. Add `connectionRetryLimit` (0..1, default 1 after acceptance) and `connectionRetryBackoffMs` (1..10000, default 500).
2. Add the two fields to the configuration panel with atomic save and revision checks.
3. Document the exact terminal, partial-output behavior, complete-tool boundary, observer fail-closed rule, replacement zero-event disable, and 0-disable option.
4. Keep legacy headers absent and preserve the existing pre-dispatch configuration semantics.

**Acceptance**
- Config schema and client tests pass.
- README matches the normative spec.
- 0 disables only the connection-limit host retry.

## Task 7 — Full validation and review

**Goal:** Verify the complete change without deployment.

**Steps**
1. Run `npm test`.
2. Run `node --test tests/stock-in-place.test.mjs tests/stock-connection-limit.test.mjs`.
3. Run CLB connection-expiration and zero-event regression suites.
4. Run strict OpenSpec validation and all capability specs.
5. Perform final whole-branch review and address Critical/Important findings.
6. Update the OpenSpec task checklist with evidence; do not archive until verified.

**Acceptance**
- All focused and stock tests pass.
- No new Critical/Important review findings.
- No active service, database, or production configuration is changed.
