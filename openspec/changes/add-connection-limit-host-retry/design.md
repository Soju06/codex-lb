## Context

CLB already recognizes the exact upstream error code `websocket_connection_limit_reached`, marks the bridge expired, requests reconnect, retires it after drain, and settles the matched request without replay. The DSH plugin currently vetoes every host retry for provider `clb`. The missing capability is a narrow, evidence-based exception at the host attempt boundary.

The host records each model attempt separately. A new attempt is the clean boundary at which partial text, reasoning, and tool-call chunks can be discarded. CLB must not concatenate a new upstream response into an ordinary Chat SSE stream that already emitted partial blocks.

## Goals / Non-Goals

**Goals**

- Retry once on the exact typed connection-limit terminal.
- Use a same-request one-shot permit, not a general fence bypass.
- Permit partial chunks only when stock host behavior proves the new attempt discards them.
- Block retry when a complete tool call was delivered or handed off for execution.
- Preserve zero-event retry, other providers, other requests, cancellation, and CLB socket retirement.

**Non-Goals**

- Generic 502/503 or message-substring retry.
- CLB mid-stream restart.
- Partial-response stitching.
- Retry after complete tool delivery/execution.
- Online deployment.

## Decisions

### 1. DSH host retry at a real attempt boundary

The plugin's `agent/request-error` hook may return `{kind:'retry'}` only when a one-shot permit matches the same `agent`, `turn`, `step`, and `signal`. The existing `agent/request` fence must recognize that permit and allow exactly one controlled re-entry; all other second entries remain blocked.

### 2. Exact typed terminal only

The permit is armed only for a trusted CLB terminal with code `websocket_connection_limit_reached`. Message text, generic 502, local watchdog 1011, no-close-frame, and zero-event transport failures do not qualify.

### 3. Trusted complete-tool delivery witness

Partial chunks are not a blocking witness. The plugin must consume a host-level complete tool-call delivery or scheduling-handoff event that proves the tool became executable. The observer must be proven active from the start of the attempt; only a confirmed absence of a complete-tool witness is eligible. An unavailable, late-attached, or missed observer is unknown and MUST fail closed. A missing `tool/call` journal entry, parseable JSON, or chunk-end alone is insufficient. If the stock host exposes no trustworthy always-active witness, the feature remains fail-closed.

### 4. Stock isolation proof before enablement

Before default-on, isolated stock-host tests must prove:

- partial text, reasoning, and tool-call attempts are discarded when the retry starts;
- a complete tool-call delivery/execution race blocks retry;
- cancellation and a second same-code terminal do not dispatch again;
- another request in the same session and other providers are unaffected;
- CLB retires the expired socket and the replacement opens a fresh connection.

### 5. Independent budget and default

The connection-limit permit is one-shot and independent of the standalone zero-event N=1 contract. To bound the combined path, the replacement HTTP request MUST set the zero-event allowance to 0. For the failure sequence without additional quota rejection or account switching, the original send plus the two recovery mechanisms adds at most two sends (three total), without changing zero-event behavior for ordinary requests. Existing quota-rejection and account-switching paths remain outside this count and are not disabled. After acceptance the DSH default is 1; 0 disables the permit. CLB without the permit keeps existing behavior.

## Risks / Trade-offs

- A retry can repeat upstream generation and billing; the user accepts this bounded cost.
- Partial text may be visible before the retry, but the new attempt must start cleanly and must not execute an incomplete tool call.
- The complete-tool witness is load-bearing. If it cannot be proven from stock host events, implementation stops at the probe and remains disabled.

## Acceptance Criteria

- Exact typed connection-limit terminal retries once through the real host hook.
- Partial text/reasoning/tool-call stock attempts recover with a clean second attempt.
- Complete tool delivery or execution-handoff race does not retry.
- Cancellation, second terminal, other request, and other provider do not dispatch extra calls.
- CLB opens a fresh socket and does not concatenate upstream responses in SSE.
- Zero-event Task 7/8 and its standalone budget remain unchanged.
- In a fixture without quota rejection or account switching, a combined first-HTTP zero-event retry followed by a connection-limit host retry dispatches the original send plus at most two recovery sends and never a fourth from these mechanisms.
