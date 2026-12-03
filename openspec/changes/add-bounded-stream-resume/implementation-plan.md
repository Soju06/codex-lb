# Bounded Stream Resume Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add one clean host-level retry for typed connection-limit, service-restart 1012, no-close-frame, and close-1000-before-completed terminals after partial output, and retry quota continuity when a safe eligible alternative account exists.

**Architecture:** CLB exposes exact typed transport terminals and preserves socket retirement. The DSH plugin owns a one-shot permit at the real host attempt boundary, guarded by an always-active complete-tool witness. Quota continuity evaluates the remaining eligible pool before blocking and reuses the existing safe rebind path.

**Tech Stack:** Python 3.14, asyncio, pytest, Node.js 24, DSH plugin hooks, stock rc.3 isolated host, OpenSpec 1.11.0.

**Spec:** `openspec/changes/add-bounded-stream-resume/`

## Global Constraints

- Exact typed terminals only: `websocket_connection_limit_reached`, `websocket_service_restart`, `websocket_no_close_frame`, `websocket_closed_before_completed_1000`.
- One DSH host retry keyed by the same `agent`, `turn`, `step`, and `signal`.
- One plugin-owned trusted `clb` adapter; no global fetch patch, no message-text classification, no cross-request side channel.
- Partial text/reasoning/tool-call chunks are eligible only after stock proof that the new attempt discards them.
- Complete tool-call delivery or scheduling handoff blocks retry.
- Observer unavailable, late-attached, or missed means unknown and fails closed.
- Replacement HTTP request sets zero-event allowance to 0.
- Without quota rejection/account switching: original send plus at most two recovery sends; no fourth.
- No CLB mid-stream SSE concatenation.
- Zero-event standalone contract and N=1 budget remain unchanged.
- Quota block remains only for whole-pool exhaustion or no safe alternative.
- No database migration, push, deployment, or active-service restart in this change.

---

### Task 1: Stock host feasibility probe

**Files:**
- Create: `tests/stock-stream-resume-probe.mjs`
- Modify: `tests/stock-rc3-host-probe.mjs`
- Modify: `tests/stock-rc3-runtime.mjs` only if a shared helper is required

**Interfaces:**
- Produces: `probeStreamResume({terminal, partialShape})` returning `{retryResult, requestEntries, finalAssistant, completeToolWitness, observerActive}`.

- [ ] **Step 1: Write the failing probe**

```js
export async function probeStreamResume({ terminal, partialShape }) {
  // Drive the real stock agent/request-error path with a synthetic first attempt.
  // Return the real retry result, request entries, final assistant, and witness state.
}
```

- [ ] **Step 2: Run the probe and verify it fails before implementation**

Run: `node tests/stock-stream-resume-probe.mjs`
Expected: FAIL because no stream-resume permit or typed terminal mapping exists.

- [ ] **Step 3: Prove clean attempt reset**

Run the probe for `text`, `reasoning`, and `tool-call` partial shapes. Assert the second `agent/request` entry occurs for the same step and the final assistant contains only second-attempt content.

- [ ] **Step 4: Identify the complete-tool witness**

Record the exact stock event name and timing that proves complete tool delivery or scheduling handoff. Prove the observer can be installed before the first attempt and remains active through completion.

- [ ] **Step 5: Apply the hard gate**

If clean reset or a trustworthy always-active witness cannot be proven, write `task-1-report.md` with the failed assumption and stop. Keep the feature disabled.

- [ ] **Step 6: Commit**

```bash
git add tests/stock-stream-resume-probe.mjs tests/stock-rc3-host-probe.mjs tests/stock-rc3-runtime.mjs
git commit -m "test: probe stock stream-resume boundary"
```

### Task 2: CLB typed transport terminals

**Files:**
- Modify: `app/modules/proxy/_service/http_bridge/upstream_events.py`
- Modify: `app/modules/proxy/_service/http_bridge/streaming.py`
- Modify: `app/modules/proxy/_service/support.py`
- Test: `tests/integration/test_chat_zero_event_retry.py`
- Test: `tests/integration/test_proxy_websocket_responses.py`

**Interfaces:**
- Produces: `classify_public_stream_terminal(close_origin, close_code, error_code, error_message) -> str | None`.
- Public codes: `websocket_connection_limit_reached`, `websocket_service_restart`, `websocket_no_close_frame`, `websocket_closed_before_completed_1000`.

- [ ] **Step 1: Write failing typed-terminal tests**

```python
def test_public_stream_terminal_1012_service_restart():
    assert classify_public_stream_terminal("peer", 1012, None, "service restart") == "websocket_service_restart"

def test_public_stream_terminal_no_close_frame():
    assert classify_public_stream_terminal("none", None, None, "no close frame received or sent") == "websocket_no_close_frame"

def test_public_stream_terminal_close_1000_before_completed():
    assert classify_public_stream_terminal("peer", 1000, None, "Upstream websocket closed before response.completed (close_code=1000)") == "websocket_closed_before_completed_1000"

def test_public_stream_terminal_rejects_local_and_unknown():
    assert classify_public_stream_terminal("local", 1012, None, "service restart") is None
    assert classify_public_stream_terminal("unknown", None, None, "no close frame received or sent") is None
```

- [ ] **Step 2: Run tests and verify RED**

Run: `pytest tests/integration/test_chat_zero_event_retry.py -k public_stream_terminal -q`
Expected: FAIL because the classifier does not exist.

- [ ] **Step 3: Implement the pure classifier**

Add `classify_public_stream_terminal` with exact evidence checks. Do not match arbitrary message substrings; use the existing trusted close provenance and normalized error code helpers.

- [ ] **Step 4: Map the public terminal in the stream error path**

Use the classifier when building the downstream `response.failed` payload. Preserve the original message and add the exact public code. Keep `websocket_connection_limit_reached` unchanged.

- [ ] **Step 5: Prove socket retirement**

Add a loopback test where the first socket emits the typed terminal and CLB retires it; the replacement request must create a new socket and must not append to the first SSE stream.

- [ ] **Step 6: Run focused tests**

Run: `pytest tests/integration/test_chat_zero_event_retry.py tests/integration/test_proxy_websocket_responses.py -q`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add app/modules/proxy/_service/http_bridge/upstream_events.py app/modules/proxy/_service/http_bridge/streaming.py app/modules/proxy/_service/support.py tests/integration/test_chat_zero_event_retry.py tests/integration/test_proxy_websocket_responses.py
git commit -m "feat: type stream-resume transport terminals"
```

### Task 3: DSH one-shot stream-resume permit

**Files:**
- Modify: `src/index.mjs`
- Test: `tests/plugin.test.mjs`

**Interfaces:**
- Produces: `StreamResumePermit` with `agent`, `turn`, `step`, `signal`, `consumed`.
- Produces: `isStreamResumeTerminal(error) -> boolean`.
- Consumes: trusted complete-tool observer state from Task 1.

- [ ] **Step 1: Write failing permit tests**

```js
test("stream-resume permit allows one controlled re-entry", () => {
  const permit = createStreamResumePermit({agent, turn: 12, step: 4, signal})
  assert.equal(permit.matches({agent, turn: 12, step: 4, signal}), true)
  assert.equal(permit.consume(), true)
  assert.equal(permit.consume(), false)
})
```

- [ ] **Step 2: Run tests and verify RED**

Run: `npm test -- --test-name-pattern="stream-resume permit"`
Expected: FAIL because the permit does not exist.

- [ ] **Step 3: Implement permit state**

Add a `WeakMap<agent, StreamResumePermit>`. The permit matches only the same `turn`, `step`, and `signal` and can be consumed once.

- [ ] **Step 4: Implement exact terminal classifier**

```js
const STREAM_RESUME_CODES = new Set([
  "websocket_connection_limit_reached",
  "websocket_service_restart",
  "websocket_no_close_frame",
  "websocket_closed_before_completed_1000",
])

export function isStreamResumeTerminal(error) {
  return STREAM_RESUME_CODES.has(error?.code)
}
```

- [ ] **Step 5: Gate request-error retry**

Return `{kind:"retry"}` only when the permit matches, the terminal is exact, the observer was active from attempt start, and no complete-tool witness exists. Otherwise preserve the current veto.

- [ ] **Step 6: Run tests**

Run: `npm test`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add src/index.mjs tests/plugin.test.mjs
git commit -m "feat: add one-shot stream-resume permit"
```

### Task 3A: Trusted `clb` adapter

**Files:**
- Create: `src/clb-adapter.mjs`
- Modify: `src/index.mjs`
- Test: `tests/plugin.test.mjs`
- Test: `tests/stock-in-place.test.mjs`

**Interfaces:**
- Produces: `createTrustedClbAdapter(ctx, config)` implementing the stock adapter contract for provider `clb`.
- Consumes: existing `llm-pi-ai/request-headers` waterfall and stock attribution helpers.
- Produces: per-response finish failure with the exact allowlisted top-level SSE `error.code` and validated `error.completed_tools` materialization.

- [ ] **Step 1: Write failing adapter tests**

```js
test("trusted clb adapter preserves exact structured terminal code", async () => {
  const finish = await runAdapterWithSse({ code: "websocket_no_close_frame", message: "neutral" })
  assert.equal(finish.reason.failure.code, "websocket_no_close_frame")
})
```

- [ ] **Step 2: Run tests and verify RED**

Run: `npm test -- --test-name-pattern="trusted clb adapter"`
Expected: FAIL because no trusted adapter exists.

- [ ] **Step 3: Implement the single-route adapter**

Register only provider `clb`; reject duplicate ownership. Consume the actual response SSE, accept only exact case-sensitive allowlisted top-level `error.code` values, and preserve normal Chat text/reasoning/tool chunks. For typed errors, validate `error.completed_tools` and materialize only explicitly completed function calls before the same-attempt error finish. Do not patch global fetch or infer codes/completion from message text or parseable deltas.

- [ ] **Step 4: Preserve header and attribution behavior**

Invoke the existing `llm-pi-ai/request-headers` waterfall in the stock request shape, then apply stock attribution. Keep pre-dispatch and zero-event headers unchanged and retain the host fence.

- [ ] **Step 5: Prove lifecycle and negatives**

Test cancellation, reader cleanup, timeout/size bounds, redirect refusal, unknown/missing/near-match codes, message-only codes, assistant content lookalikes, other providers, and duplicate adapter ownership.

- [ ] **Step 6: Run stock compatibility tests**

Run: `npm test && node --test tests/stock-in-place.test.mjs`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add src/clb-adapter.mjs src/index.mjs tests/plugin.test.mjs tests/stock-in-place.test.mjs
git commit -m "feat: preserve typed clb terminal codes"
```

### Task 4: Replacement request disables zero-event allowance

**Files:**
- Modify: `src/index.mjs`
- Test: `tests/plugin.test.mjs`
- Test: `tests/stock-in-place.test.mjs`

**Interfaces:**
- Consumes: `StreamResumePermit.consumed` and the trusted adapter from Task 3A.
- Produces: replacement request header `X-Codex-LB-Zero-Event-Retry: v=1; retries=0; initial-backoff-ms=<configured>`.

- [ ] **Step 1: Write failing header test**

```js
test("controlled replacement disables zero-event retry", () => {
  const headers = requestHeaders({ provider: "clb", controlledReplacement: true })
  assert.equal(headers.get("x-codex-lb-zero-event-retry"), "v=1; retries=0; initial-backoff-ms=1000")
})
```

- [ ] **Step 2: Run test and verify RED**

Run: `npm test -- --test-name-pattern="controlled replacement"`
Expected: FAIL because the replacement still emits the normal zero-event budget.

- [ ] **Step 3: Mark request-local replacement state**

When the permit is consumed, set a request-local flag that the next `llm-pi-ai/request-headers` call reads. Clear it after header construction.

- [ ] **Step 4: Emit zero-event retries=0 only for replacement**

Keep the first request header unchanged. Do not alter the pre-dispatch header.

- [ ] **Step 5: Add stock combined-sequence test**

First HTTP uses zero-event retry, then stream-resume opens one replacement HTTP with zero-event disabled. Assert at most three physical sends and no fourth.

- [ ] **Step 6: Run tests**

Run: `npm test && node --test tests/stock-in-place.test.mjs`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add src/index.mjs tests/plugin.test.mjs tests/stock-in-place.test.mjs
git commit -m "fix: bound combined stream recovery sends"
```

### Task 5A: Authoritative completed-tool evidence and same-attempt veto

**Files:**
- Modify: `app/core/openai/chat_responses.py`
- Modify: `app/modules/proxy/_service/http_bridge/upstream_events.py`
- Modify: `src/clb-adapter.mjs`
- Test: `tests/integration/test_stock_stream_resume_joint.py`
- Test: `tests/stock-stream-resume.test.mjs`

**Interfaces:**
- Produces: typed error envelope field `error.completed_tools: [{call_id, item_type, name, arguments}]`.
- Consumes: trusted `response.output_item.done` function-call items only.
- Produces: validated stock-shaped complete tool block published through the host assembler before the same-attempt typed failure.

- [ ] **Step 1: Write failing CLB evidence tests**

```python
def test_typed_error_includes_only_output_item_done_tools():
    state = build_chat_state_with_output_item_done(call_id="call_1", name="working_directory", arguments="{}")
    payload = typed_error_payload(state, code="websocket_no_close_frame")
    assert payload["error"]["completed_tools"] == [
        {"call_id": "call_1", "item_type": "function_call", "name": "working_directory", "arguments": "{}"}
    ]

def test_parseable_delta_without_output_item_done_has_no_completed_tool():
    state = build_chat_state_with_tool_delta(call_id="call_1", name="working_directory", arguments="{}")
    payload = typed_error_payload(state, code="websocket_no_close_frame")
    assert "completed_tools" not in payload["error"]
```

- [ ] **Step 2: Run tests and verify RED**

Run: `pytest tests/integration/test_stock_stream_resume_joint.py -k completed_tools -q`
Expected: FAIL because typed errors do not yet carry completed-tool evidence.

- [ ] **Step 3: Track authoritative completed items in CLB**

Extend Chat stream state to record full supported function-call items only when the upstream event is `response.output_item.done`. Reject duplicate call IDs, unsupported item types, missing names/arguments, and contradictory lifecycle state. Include the validated list as `error.completed_tools` only on typed stream-resume errors.

- [ ] **Step 4: Materialize completed tools in the trusted adapter**

When a typed error contains `completed_tools`, validate each entry and emit the stock-shaped complete tool-call block through the normal host assembler before yielding the exact typed error finish. Never emit a successful finish or `[DONE]` first. Never schedule or execute the tool on the failed attempt.

- [ ] **Step 5: Prove the strict same-attempt veto**

Run the archived stock host with one valid completed tool followed by an eligible typed terminal. Assert one POST, a contiguous failed attempt, a real post-assembly complete-tool witness, exact typed failure, zero `tool/call` / `tool/result`, zero tool middleware, and no replacement POST.

- [ ] **Step 6: Prove partial and malformed controls**

Assert partial tool deltas without `output_item.done` remain eligible; malformed, duplicate, unsupported, missing, or contradictory completion evidence fails closed with no retry. Assert ordinary successful Chat tool behavior is unchanged.

- [ ] **Step 7: Run focused tests**

Run: `pytest tests/integration/test_stock_stream_resume_joint.py -k 'completed_tools or same_attempt' -q` and `node --test tests/stock-stream-resume.test.mjs`
Expected: PASS.

- [ ] **Step 8: Commit**

```bash
git add app/core/openai/chat_responses.py app/modules/proxy/_service/http_bridge/upstream_events.py tests/integration/test_stock_stream_resume_joint.py
git commit -m "feat: carry completed tool evidence on typed errors"
```

Commit the adapter and stock tests separately in the plugin worktree.

### Task 5: Stock partial-attempt recovery tests

**Files:**
- Create: `tests/stock-stream-resume.test.mjs`
- Modify: `tests/stock-stream-resume-probe.mjs`
- Modify: `tests/stock-rc3-runtime.mjs` if shared fixture support is needed

**Interfaces:**
- Consumes: `probeStreamResume` from Task 1 and the permit from Task 3.

- [ ] **Step 1: Add parameterized fixtures**

For each terminal in `websocket_connection_limit_reached`, `websocket_service_restart`, `websocket_no_close_frame`, `websocket_closed_before_completed_1000`, and each shape in `text`, `reasoning`, `tool-call`, `lifecycle-only`, create a first attempt that emits the shape and then the exact typed terminal. The `lifecycle-only` fixture sends `response.created` and `response.in_progress` with no text, reasoning, or tool-call delta, matching session-449b turn 32 / step 25.

- [ ] **Step 2: Assert clean recovery**

Each case must show two HTTP requests, one host retry, one final assistant message, and no first-attempt partial blocks in the final message.

- [ ] **Step 3: Assert no incomplete tool execution**

For partial tool-call cases, assert zero `tool/call` events from the first attempt and exactly one valid tool result if the second attempt completes the call.

- [ ] **Step 4: Run tests and verify RED before fixture completion**

Run: `node --test tests/stock-stream-resume.test.mjs`
Expected: FAIL until the permit and typed terminal path are fully wired.

- [ ] **Step 5: Run GREEN**

Run: `node --test tests/stock-stream-resume.test.mjs`
Expected: PASS for all sixteen combinations.

- [ ] **Step 6: Commit**

```bash
git add tests/stock-stream-resume.test.mjs tests/stock-stream-resume-probe.mjs tests/stock-rc3-runtime.mjs
git commit -m "test: cover typed stream-resume recovery"
```

### Task 6: Quota continuity retry with viable alternative

**Files:**
- Modify: `app/modules/proxy/_service/http_bridge/upstream_events.py`
- Modify: `app/modules/proxy/_service/http_bridge/streaming.py`
- Modify: `app/modules/proxy/selection_errors.py` only if public mapping changes
- Test: `tests/integration/test_chat_bridge_request_recovery.py`
- Test: `tests/integration/test_proxy_transient_retry.py`

**Interfaces:**
- Produces: `quota_continuity_decision(request_state, session, candidate_accounts) -> "retry" | "blocked"`.
- Reuses: existing `chat_quota_switch_allowed`, `chat_quota_tool_replay_anchor`, and `_ChatBridgeQuotaRejected`.

- [ ] **Step 1: Write failing quota tests**

```python
def test_current_account_exhausted_with_viable_alternative_retries():
    decision = quota_continuity_decision(request_state, session, candidate_accounts=[other_eligible])
    assert decision == "retry"

def test_whole_pool_exhausted_blocks():
    decision = quota_continuity_decision(request_state, session, candidate_accounts=[])
    assert decision == "blocked"

def test_unsafe_continuity_blocks():
    request_state.chat_quota_tool_replay_anchor = None
    decision = quota_continuity_decision(request_state, session, candidate_accounts=[other_eligible])
    assert decision == "blocked"
```

- [ ] **Step 2: Run tests and verify RED**

Run: `pytest tests/integration/test_chat_bridge_request_recovery.py -k quota_continuity -q`
Expected: FAIL because the current path blocks before evaluating a viable alternative.

- [ ] **Step 3: Extract the continuity decision**

Move the existing guard conditions into `quota_continuity_decision`. Return `"retry"` only when a candidate exists and all existing safety checks pass.

- [ ] **Step 4: Use the existing quota switch path**

When the decision is `"retry"`, set `chat_quota_rejection`, release the old reservation through the existing path, and let the current selector choose the eligible alternative. Do not add a second retry mechanism.

- [ ] **Step 5: Preserve blocked cases**

Use the existing selector and pool-exhaustion error for whole-pool quota exhaustion; return `account_quota_continuity_blocked` for unsafe continuity.

- [ ] **Step 6: Run focused and regression tests**

Run: `pytest tests/integration/test_chat_bridge_request_recovery.py tests/integration/test_proxy_transient_retry.py -q`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add app/modules/proxy/_service/http_bridge/upstream_events.py app/modules/proxy/_service/http_bridge/streaming.py tests/integration/test_chat_bridge_request_recovery.py tests/integration/test_proxy_transient_retry.py
git commit -m "fix: retry safe quota continuations"
```

### Task 7: Configuration, client panel, and documentation

**Files:**
- Modify: `src/index.mjs`
- Modify: `src/client.js`
- Test: `tests/plugin.test.mjs`
- Test: `tests/client.test.mjs`
- Modify: `README.md`

**Interfaces:**
- Produces: `streamResumeRetries` (0..1, default 0 including after acceptance).
- Produces: `streamResumeBackoffMs` (0..10000, default 500).

- [ ] **Step 1: Add schema tests**

```js
test("stream-resume config defaults off before acceptance", () => {
  assert.equal(Config({}).streamResumeRetries.get(), 0)
  assert.equal(Config({streamResumeBackoffMs: 0}).streamResumeBackoffMs.get(), 0)
})
```

- [ ] **Step 2: Run tests and verify RED**

Run: `npm test -- --test-name-pattern="stream-resume config"`
Expected: FAIL because the config fields do not exist.

- [ ] **Step 3: Add config fields**

Add `streamResumeRetries: z.number().step(1).min(0).max(1).default(0).volatile()` and `streamResumeBackoffMs: z.number().step(1).min(0).max(10_000).default(500).volatile()`.

- [ ] **Step 4: Add client panel fields**

Add both fields to the existing recovery panel with atomic save and revision checks. Do not add route editors.

- [ ] **Step 5: Update README**

Document the four exact terminals, partial-output behavior, complete-tool hard stop, observer fail-closed rule, replacement zero-event disable, quota policy, bounded send count, and 0-disable option.

- [ ] **Step 6: Run tests**

Run: `npm test`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add src/index.mjs src/client.js tests/plugin.test.mjs tests/client.test.mjs README.md
git commit -m "feat: configure bounded stream resume"
```

### Task 8: Full validation and final review

**Files:**
- Modify: `openspec/changes/add-bounded-stream-resume/tasks.md`
- Create: `.superpowers/sdd/implementation-plan/task-8-report.md`

- [ ] **Step 1: Run plugin tests**

Run: `npm test && node --test tests/stock-in-place.test.mjs tests/stock-stream-resume.test.mjs tests/stock-trusted-adapter.test.mjs`
Expected: PASS.

- [ ] **Step 2: Run CLB regression suites**

Run: `pytest tests/integration/test_chat_zero_event_retry.py tests/integration/test_chat_bridge_request_recovery.py tests/integration/test_proxy_transient_retry.py tests/integration/test_proxy_websocket_responses.py -q`
Expected: PASS or documented baseline-only failures.

- [ ] **Step 3: Validate OpenSpec**

Run: `npx --yes @fission-ai/openspec@1.11.0 validate add-bounded-stream-resume --strict --no-interactive`
Then: `npx --yes @fission-ai/openspec@1.11.0 validate --specs --no-interactive`
Expected: change valid; all specs pass.

- [ ] **Step 4: Run repository checks**

Run Ruff, type, architecture, cancellation, timing-seam, and settings-tier checks. Compare failures with the Task 8 zero-event baseline; do not claim green when baseline checks fail.

- [ ] **Step 5: Final whole-branch review**

Dispatch independent spec and code reviewers. Fix all Critical/Important findings and re-review the scoped diff.

- [ ] **Step 6: Record evidence and commit**

Update `tasks.md` with exact evidence and commit the documentation. Do not archive until verified.

```bash
git add openspec/changes/add-bounded-stream-resume/tasks.md .superpowers/sdd/implementation-plan/task-8-report.md
git commit -m "docs: record bounded stream-resume verification"
```

## Self-Review

- Spec coverage: typed terminals, host boundary, complete-tool witness, bounded sends, quota continuity, config, and verification each map to a task.
- Placeholder scan: no TBD/TODO placeholders; every code step names files and expected results.
- Type consistency: `StreamResumePermit`, `probeStreamResume`, `classify_public_stream_terminal`, and `quota_continuity_decision` use the same names and return shapes across tasks.
