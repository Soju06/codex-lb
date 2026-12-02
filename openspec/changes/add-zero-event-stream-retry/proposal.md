## Why

Production DSH sessions intermittently receive `stream_incomplete` after an upstream WebSocket failure with no downstream-visible output. Two precise shapes are confirmed: peer-sent 1011 with `keepalive ping timeout`, and transport EOF with `no close frame received or sent`. The latter is the primary target after the user's correction; on 2026-12-02 it appeared at 370 ms, 1.477 s, and 52.294 s, always with `sent_unconfirmed`, zero application events, zero downstream output, and `close_code=null`.

DSH currently stops because its recovery plugin makes CLB the sole retry owner, while CLB's existing v1 proof permits retry only for `not_dispatched`. Hermes continues because its client performs a fresh stream attempt after an undelivered transient failure. The desired behavior is bounded continuity for these exact zero-event shapes without weakening the rule for requests that produced any application event or downstream business output.

## What Changes

- Add an opt-in Chat header `X-Codex-LB-Zero-Event-Retry: v=1; retries=0..1; initial-backoff-ms=0..10000`.
- Permit CLB to retry one logical streaming Chat request inside the same HTTP response only for a typed `peer_1011` or `no_close_frame` failure, with `sent_unconfirmed`, no monotonic application-event witness, no downstream business yield, a live deadline, and remaining budget.
- Require typed physical-attempt evidence before the finalizer publishes `response.failed`/EOF, releases the original reservation, or writes the logical error row.
- Preserve the actual sending account, final Lite frame, cache identity, API-key scope, original deadline, and single logical settlement. If any identity cannot be preserved, do not retry.
- Keep SSE `: keepalive` comments out of the new application-event and business-yield predicates while preserving dispatch-recovery v1 semantics.
- Add structured logs with failure kind, close provenance, attempt number, event witness, yield witness, outcome, and stop reason.
- Add the companion DSH 0.2.0 configuration. After acceptance it defaults to one retry; 0 disables it. CLB without the new header retains existing behavior.

## Capabilities

- `chat-completions-compat`: added zero-event stream recovery for two typed failure categories and modified Lite replay wording.
- `proxy-runtime-observability`: added low-cardinality retry decision and outcome logging.

## Impact

- CLB code: `app/core/openai/dispatch_recovery.py`, `app/modules/proxy/_service/http_bridge/chat_recovery.py`, `streaming.py`, and the finalizer/event paths that must expose typed physical-attempt evidence before settlement.
- Tests: protocol parsing, typed failure provenance, application-event witness, SSE heartbeat handling, bridge lifecycle/reservation ownership, exact Lite frame/account/cache identity, cancellation/deadline behavior, and joint DSH-header compatibility.
- No database migration, no new global `CODEX_LB_*` setting, no change to quota-account walk semantics, and no intermediate error row for a logical request that ultimately succeeds.
- The current CLB worktree already contains uncommitted disconnect-diagnostics changes. Implementation must layer on top of those edits and preserve them.

## Non-Goals

- Generic HTTP 502/503 recovery.
- Local watchdog 1011, unknown close provenance, or no-close-frame failures after any application event.
- Retrying after `response.created`, text, reasoning, tool-call deltas, finish markers, or any downstream business output.
- Partial-stream continuation, transcript stitching, or tool-call replay.
- Re-encoding Lite or changing account routing policy.
- N greater than 1 in the first release.
- Making the DSH plugin retry independently of CLB.
