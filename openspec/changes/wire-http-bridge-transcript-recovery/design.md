## Context

The transcript-core stacks are separate releases. The schema-only release
(`add-http-bridge-transcript-core`) expanded `http_bridge_operations` and
shipped the deterministic helpers. The gated capture release
(`wire-http-bridge-transcript-capture`) wired the writer and kept the replay-
input columns and any recovery read unwired. This change wires the recovery
reader as the second gated follow-up; the unsafe partial-replay path remains
a later, independently-gated release.

## Decisions

- Gate the reader behind one T4 kill switch,
  `http_responses_session_bridge_complete_transcript_recovery_enabled`
  (default `false`). The reader dispatches a server-constructed replay body
  without a client-visible anchor, so it cannot be a default; explicit
  `true` is the opt-in and reverting to `false` stops all recovery reads
  immediately.
- Keep the bounds as module-level `getattr` defaults (256 turns / 8 MiB /
  4096 input items), not settings. An over-bound transcript fails closed and
  is never truncated: a partial transcript is never marked complete.
- One trigger site: the stale-anchor branch of the parsed upstream event
  handler. The trigger is unconditional; the flag gate lives inside the
  reader, so every failure path (flag off, ineligible, lookup error, CAS
  loss) leaves the fail-closed stale-anchor rewrite untouched. A successful
  recovery returns before the 502 override and the rewrite.
- Exactly one complete-transcript recovery replay per request: the reader
  counts `complete_transcript_recovery_count` and refuses a second fresh
  replay after the first dispatch.
- The replay builder accepts only the canonical completed-turn chain: each
  durable turn stores its request body and terminal output; the preceding
  response output is inserted before the delta and the stale anchor removed.
  A client-supplied self-contained root is accepted only when its input is
  provably self-contained and account-neutral, and only when its represented
  depth is proven within the turn bound.
- The durable rebind is a single write transaction: owner fence, operation
  validation, spool reset (both chunk and row backends), and the new
  submitted body commit together, so a failed rebind leaves the original
  operation fenced instead of exposing a retryable `failed` row between the
  old-anchor retirement and the replay rebind.
- The recovery generation is fenced by compare-and-set claims on
  `recovery_dispatch_count` (rebind claims `expected`; the pre-dispatch
  rollback refunds exactly `expected + 1`) plus a durable `rebind_claim_id`
  token written by the rebind and required by the rollback. The generation
  count alone cannot prove *which attempt* committed the generation: a losing
  caller whose rebind raised before reading the row still observes the
  winner's advanced count, and its compensation would refund the winner's
  in-flight replay. The claim token is unique per recovery attempt, so a
  rollback only matches the row this attempt's rebind actually committed; a
  concurrent winner's generation is never undone. The per-session reader
  serializes stale-anchor handlers, so the token is a second fence for the
  ambiguous-exception window, not a replacement for the generation CAS. A
  stale cleanup cannot roll back a newer dispatch because the fence demands
  the exact advanced generation and the committed claim token; the worst
  case of a lost response after a committed rebind is a lost retry, never a
  duplicate dispatch or an undone winner.
- The rebind clears the spool and marks the operation
  `event_spool_complete=False`, which makes mixed stale flushes
  replay-ineligible; the recovery reader reads the generation from the
  durable snapshot (`original_operation` via `_get_http_bridge_operation_
  snapshot`), so no batcher generation machinery is needed.
- The replay-input snapshot (`response_replay_input_*`) is collected on the
  terminal completion path only while the recovery flag is enabled, and its
  represented turn count is proven against the durable parent chain. An
  unsnapshotted root retains a positive over-bound marker so a later reader
  cannot treat it as one represented turn and bypass `max_turns`.
- Recovery dispatch reuses the bounded fresh-upstream retry path; a
  pre-dispatch failure (including cancellation and ambiguous exceptions)
  runs the same pre-dispatch compensation as every other retry so a fenced
  rebind cannot strand the operation.
- The root-recovery fallback only fires for a client-supplied root that was
  never armed with a durable anchor. Upstream's submit-path registration gate
  (``request_submit.py``) requires ``previous_response_id``/rebind/recovery-
  attempt before an operation is registered, so an armed root never registers
  an operation and the reader's ``root_recovery`` branch fails closed cleanly
  rather than dispatching an unregistered root. This is a documented
  limitation, not a port: the durable-anchor root path is out of scope for
  this change.

## Non-goals

- No unsafe partial-replay path (`_try_unsafe_partial_transcript_recovery`,
  `unsafe_partial_replay_*`): it ships later behind its own independent
  gate.
- No pre-created-retry entry or fork-specific recovery-candidate reader:
  only the stale-anchor trigger is ported.
- No dashboard toggle: the flag is a T4 environment kill switch like the
  bridge kill switch itself.
- No edits to archived OpenSpec records.