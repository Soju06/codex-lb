## Context

The shipped DSH `dsh-clb-recovery` 0.2.0 package entry sends `X-Codex-LB-Pre-Dispatch-Retry` and fences host-level resubmission. It does not run the legacy `transport.mjs` fetch probe. A plugin-local stream retry would therefore require new buffering and replay machinery in DSH, while CLB already owns the logical bridge loop, physical request state, upstream event decoding, downstream-yield boundary, finalizer, and reservation cleanup.

The primary observed failure is a sent-but-unconfirmed WebSocket EOF with no close frame and no application event. Peer-sent 1011 is a second typed category. Generic 502/503, local watchdog closes, and unknown provenance are excluded.

## Goals / Non-Goals

**Goals**

- Recover `peer_1011` and `no_close_frame` zero-event failures at most once by default.
- Keep CLB as the sole retry owner and preserve the DSH host fence.
- Make duplicate generation/billing risk explicit and bounded.
- Prove that any application event or downstream business output disables retry.
- Preserve the actual sending account, final Lite frame, cache identity, original deadline, and single logical settlement.
- Default the DSH companion to one retry only after acceptance; 0 disables it.

**Non-Goals**

- Generic 502/503, local watchdog 1011, unknown close provenance, or partial-stream continuation.
- Tool-call replay or transcript stitching.
- N greater than 1 in the first release.
- Changes to quota failover, account selection, or dispatch-recovery v1 evidence.

## Decisions

### 1. CLB-owned retry inside one logical HTTP request

The DSH plugin sends the new opt-in header and otherwise keeps its 0.2.0 behavior. CLB catches eligible physical-attempt evidence in the bridge coordinator, closes and settles the failed attempt, waits, and invokes the bridge implementation again with the same logical request. The downstream HTTP response remains open throughout. A successful replacement exposes no intermediate failure.

### 2. Separate protocol from dispatch-recovery v1

Dispatch-recovery v1 answers whether a request was provably not dispatched. Both new categories remain `unconfirmed`; the new protocol must not rewrite that fact or authorize host resubmission.

Grammar:

```text
X-Codex-LB-Zero-Event-Retry: v=1; retries=1; initial-backoff-ms=1000
```

Bounds are `retries=0..1` and `initial-backoff-ms=0..10000`. Missing or malformed headers preserve existing behavior. After acceptance, the DSH companion defaults to 1 and 1000 ms; 0 omits the allowance. CLB without the header remains unchanged.

### 3. Typed failure evidence and strict eligibility

A physical attempt is eligible only when all conditions hold:

- The logical request opted in with budget remaining.
- The terminal error is `stream_incomplete`.
- The failure is exactly one of:
  - `peer_1011`: `close_origin=peer`, `close_code=1011`, with typed received-before-sent provenance;
  - `no_close_frame`: `close_origin=none`, `close_code=null`, with the exact no-close-frame transport evidence.
- The attempt is `sent_unconfirmed`.
- A monotonic `application_event_seen` witness is false. This includes events omitted from `response_event_count`, such as buffered reasoning.
- No downstream business block was yielded. SSE `: keepalive` comments do not count.
- The request was not cancelled and the original deadline remains live.

The predicate is evaluated from CLB's own typed evidence, never from client-supplied fields. Any application event, downstream business yield, local watchdog close, unknown provenance, generic 502/503, or identity mismatch makes the attempt ineligible.

### 4. Evidence precedes finalization and logical settlement

The finalizer currently queues `response.failed`/EOF, releases the original reservation, and writes the error row before its terminal catch. The implementation MUST expose typed physical-attempt evidence to the coordinator before those actions. The logical request settles only after the zero-event retry decision. A successful replacement produces one final result and one logical request record; an exhausted retry returns the final terminal error using the existing shape.

### 5. Exact account, frame, and cache identity

The replacement MUST reuse the actual sending account, the final already-built Lite frame when applicable, and the final cache identity. It does not cross accounts and does not re-run conversion or Lite selection. Soft affinity does not relax this rule. If any identity cannot be preserved, CLB fails closed without retrying.

### 6. One replacement, explicit budget ordering

The first release allows N=1. Pre-dispatch recovery retains its current before-send precedence. Quota-account walk retains its explicit-rejection semantics. Existing reader recovery retains precedence; if it has already replayed or any application event/business yield exists, the new branch is ineligible. The new branch adds at most one physical send after an eligible sent-but-unconfirmed failure and never stacks with another post-send recovery. The total physical-send upper bound is the existing documented maximum plus one; N=2 is not exposed.

### 7. Observability

Emit one structured decision log when an eligible failure is observed and one outcome log when the logical request settles. Fields are limited to:

- ingress `request_id`;
- `failure_kind=` `peer_1011` or `no_close_frame`;
- `close_origin`, `close_code`;
- physical attempt number;
- `application_event_seen`;
- `downstream_business_yielded`;
- retry outcome (`retried`, `succeeded`, `exhausted`, `cancelled`, `deadline`, `ineligible`);
- low-cardinality stop reason.

Do not log prompt content, raw headers, API keys, proxy credentials, full request bodies, or account tokens.

## Failure Modes

- **Event races the predicate:** the monotonic witness or yield flag changes before admission; the attempt becomes ineligible.
- **Finalizer settles too early:** the typed evidence hook must run before terminal publication, reservation release, and error-row write; tests must assert ordering.
- **Old bridge cleanup fails:** do not start a replacement; preserve the original error.
- **Reservation transfer fails:** fail closed; never settle the same reservation twice.
- **Account/frame/cache identity changes:** reject the replacement rather than crossing ownership or re-encoding Lite.
- **Cancellation or deadline during backoff:** stop without another attempt and clean up once.
- **Malformed opt-in header:** ignore the new allowance and preserve existing behavior.
- **Second eligible failure:** return the second error without a third attempt.

## Alternatives Considered

### DSH-plugin-only retry

Rejected because the shipped 0.2.0 plugin does not contain the legacy fetch probe; adding stream buffering and replay in DSH would be more invasive and would duplicate CLB's lifecycle ownership.

### CLB retry after any stream error

Rejected because it would authorize replay after text, reasoning, tool calls, generic 502/503, or unknown/local closes.

### Manual one-click continuation

Remains the fallback after retry exhaustion but does not provide the requested automatic continuity.

## Risks / Trade-offs

- A zero-event failure may still have consumed upstream tokens or quota; the single retry deliberately accepts that bounded cost.
- The path adds one physical send and must prove exact reservation, bridge, and finalizer ordering.
- Lite replay is a deliberate exception limited to the identical typed zero-event categories.
- The implementation must coexist with current uncommitted disconnect-diagnostics edits.

## Rollout

1. Land CLB protocol and recovery support; absent header keeps old behavior.
2. Add the DSH 0.2.0 companion configuration and joint tests.
3. Run isolated end-to-end acceptance using the real no-close-frame Lite shape and negative cases.
4. After acceptance, ship the DSH default as 1; 0 disables. No online change is authorized by this design task.

## Acceptance Criteria

- A real-shaped no-close-frame Lite attempt that was sent, produced no close frame and no application event, retries once and can succeed with one final result/request record.
- A typed peer-1011 zero-event attempt retries once under the same budget.
- SSE keepalive comments alone do not block retry; any non-comment application data blocks it.
- Any application event or downstream business yield prevents retry.
- Generic 502/503, local watchdog 1011, and unknown close provenance prevent retry.
- The second eligible failure returns the final error without a third attempt.
- Cancellation/deadline clean up once and do not extend the original deadline.
- Actual account, final Lite frame, and cache identity are preserved; mismatch fails closed.
- Dispatch-recovery v1 evidence and DSH host fencing remain unchanged.
- Existing quota, dial-reconnect, reader-recovery, partial-stream, and request-log tests remain green.
