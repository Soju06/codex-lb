## Context

The zero-event retry is intentionally narrow: it only handles a physical attempt that produced no application event. Production errors after partial tool-call chunks therefore need a different boundary. DSH records each model attempt separately, so a host-level retry can discard partial blocks cleanly. CLB must expose exact typed terminals and must not join two upstream responses in one ordinary Chat SSE stream.

Quota continuity is a separate axis. The existing guard correctly prevents unsafe account switching, but it currently blocks even when a safe eligible alternative exists. The agreed policy is to retry when the pool is not exhausted and continuity can be re-established.

## Goals / Non-Goals

**Goals**

- One clean host retry for the four typed transport terminals.
- One safe quota rebind/retry when another eligible account exists.
- Preserve complete-tool and cancellation hard stops.
- Preserve standalone zero-event semantics and bound combined sends.

**Non-Goals**

- Generic transport retry, substring matching, unlimited retries.
- CLB SSE concatenation.
- Retry after complete tool delivery/handoff.
- Deployment or active-service restart in this change.

## Decisions

### 1. Exact public typed terminals

CLB SHALL emit one of these exact public error codes:

- `websocket_connection_limit_reached` for the existing connection-expiry terminal.
- `websocket_service_restart` for trusted 1012 service-restart close evidence.
- `websocket_no_close_frame` for trusted no-close-frame evidence.
- `websocket_closed_before_completed_1000` for trusted peer close code 1000 before `response.completed`, after deterministic payload validation has ruled out known invalid schema/function-parameter requests.

The plugin SHALL NOT infer eligibility from message text. Generic `stream_incomplete`, 502/503, local watchdog, and unknown provenance remain ineligible. Close code 1000 SHALL NOT be retried when CLB has deterministic client-payload evidence such as an invalid strict schema or invalid function parameters; the existing local 400 pre-validation remains authoritative.

Because the stock Chat adapter erases the exact wire code, the plugin SHALL own a single-route trusted `clb` adapter that consumes only structured top-level SSE error codes from the configured trusted endpoint, preserves the existing Chat stream semantics, header waterfall, attribution, cancellation, and host fence, and rejects duplicate route ownership. Global fetch patching, message classification, and cross-request side channels are forbidden.

### 2. Host retry at a real attempt boundary

The plugin's `agent/request-error` hook may return `{kind:'retry'}` only when a one-shot permit matches the same `agent`, `turn`, `step`, and `signal`. The existing `agent/request` fence recognizes that permit and allows exactly one controlled re-entry. All other second entries remain blocked.

### 3. Trusted complete-tool witness

Partial chunks are not a blocking witness. A host-level complete tool-call delivery or scheduling-handoff event is the hard stop. The observer must be installed before the first attempt and remain active through completion. Missing, late, or missed observation is unknown and fails closed. A journal entry, parseable JSON, or chunk-end alone is insufficient.

### 3.1 Authoritative completed-tool evidence

CLB SHALL track completed tool items only from trusted `response.output_item.done` events. When emitting a typed stream-resume error, it SHALL include a structured `error.completed_tools` array containing `call_id`, `item_type`, `name`, and `arguments` for supported completed function calls. Parseable argument deltas, `finish_reason`, bare block ends, and journal records SHALL NOT create completion evidence.

The trusted adapter SHALL validate each completed tool, materialize a stock-shaped complete tool block through the normal host assembler before yielding the same-attempt typed error finish, and never schedule or execute the tool on the failed attempt. Missing, malformed, duplicate, unsupported, or contradictory evidence SHALL fail closed. Ordinary successful Chat streams SHALL retain their existing behavior.

### 4. Stock isolation proof before enablement

Before default-on, isolated stock rc.3 tests must prove:

- partial text, reasoning, and tool-call attempts are discarded on retry;
- complete tool delivery/handoff blocks retry;
- cancellation and a second same-code terminal do not dispatch again;
- another request and other providers are unaffected;
- CLB retires the old socket and the replacement opens a fresh connection.

If the host exposes no trustworthy always-active witness, implementation stops at the probe and remains disabled.

### 5. Independent budget and default

The stream-resume permit is one-shot and independent of zero-event N=1. The replacement HTTP request MUST set zero-event allowance to 0. Without quota rejection or account switching, the original send plus the two recovery mechanisms is capped at three physical sends. The default remains 0, including after acceptance; 0 disables recovery and 1 explicitly opts in.

### 6. Quota continuity retry

When the current account returns a trusted usage-limit terminal, CLB SHALL evaluate the remaining eligible pool before returning `account_quota_continuity_blocked`. If another eligible account exists and the continuation can be safely re-established, CLB SHALL use the existing quota switch/rebind path and retry within the existing budget. Whole-pool quota exhaustion retains the existing pool-exhaustion error (`usage_limit_reached`); unsafe continuity retains `account_quota_continuity_blocked`. Tests must cover current-account exhaustion with a viable alternative, whole-pool exhaustion, and unsafe continuity.

## Risks / Trade-offs

- A retry can repeat upstream generation and billing; the user accepts the bounded cost.
- Partial text may be visible before retry, but the new attempt must start cleanly and never execute an incomplete tool call.
- The complete-tool witness and quota safety proof are load-bearing; missing evidence fails closed.
- Typed public codes are an API-visible change and require compatibility tests.

## Acceptance Criteria

- Each typed terminal retries once through the real host hook.
- Partial text/reasoning/tool-call stock attempts recover with a clean second attempt.
- Complete tool delivery/handoff, observer uncertainty, cancellation, second terminal, other request, and other provider do not dispatch extra calls.
- CLB opens a fresh socket and does not concatenate SSE responses.
- Replacement HTTP disables zero-event allowance; combined sequence is bounded.
- Current-account quota exhaustion with a safe eligible alternative retries; whole-pool exhaustion and unsafe continuity still block.
- Zero-event standalone contract and tests remain unchanged.
