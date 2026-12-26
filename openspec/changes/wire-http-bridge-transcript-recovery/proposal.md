# Change: wire HTTP bridge transcript recovery

## Why

The `wire-http-bridge-transcript-capture` release wired the gated capture
writer and shipped the deterministic transcript helpers, but deliberately left
the recovery reader unwired: the transcript-core replay-input columns stay
empty and a stale-anchor `previous_response_not_found` always fails the turn
with the fail-closed `stream_incomplete` rewrite. The durable chain now has a
writer, so this change delivers the follow-up gated release — the recovery
(reader) stack — behind its own kill switch, while keeping the unsafe
partial-replay path for a later independently-gated release.

The recovery reader dispatches a server-constructed replay body without a
client-visible anchor, so it is opt-in: the new flag defaults to `false` and
the default-off release keeps the request path on the fail-closed rewrite.

## What Changes

- Add one T4 kill switch,
  `http_responses_session_bridge_complete_transcript_recovery_enabled`
  (default `false`), for the gated transcript-core recovery reader. Bounds
  are read through `getattr` module defaults (256 turns / 8 MiB / 4096 input
  items), not settings: the never-tuned-tunables precedent keeps the settings
  budget at one field.
- Add the recovery builders to `complete_transcript.py`:
  `build_complete_replay_payload` (unanchored `response.create` body from the
  durable turn chain), `build_unanchored_root_replay_payload` (client-
  supplied self-contained root), and `derive_replay_input_turn_count`, each
  validated by the merged account-neutral replay validators. Ambiguous,
  unsupported, or over-bound transcripts fail closed — never truncated.
- Add the recovery trigger in the parsed upstream event handler's
  stale-anchor branch: when the gated reader fires it returns before the 502
  override and the fail-closed rewrite; every failure leaves the ordinary
  handling untouched. A single recovery replay per request is authorized.
- Arm root recovery in the request-submit path for hard-continuity requests
  whose durable chain has a latest response id but whose client anchor is
  absent (compaction-proof).
- Add the durable repository primitives behind the owner fence:
  `get_complete_transcript` (request/output chain without requiring SSE
  spool replay) and `rebind_operation_for_complete_transcript` (atomic
  rebind + spool reset + recovery generation advance). The existing
  `rollback_operation_before_dispatch` gains a fenced
  `expected_recovery_dispatch_count` refund claim; `update_operation` and
  the coordinator carry the replay-input snapshot fields.
- Collect the replay-input snapshot (`response_replay_input_*`) on the
  terminal completion path when the recovery flag is enabled, with the
  represented-turn depth proven against the durable parent chain; a
  positive over-bound marker is retained so an unsnapshotted root is never
  mistaken for one represented turn.
- The recovery generation is fenced by CAS claims on the operation row
  (`recovery_dispatch_count == expected` for rebind, `expected + 1` for the
  refund rollback) plus a durable `rebind_claim_id` claim token written by the
  rebind and required by the rollback, so compensation is fenced to the
  recovery attempt that actually committed and a concurrent winner's
  generation is never refunded. The worst case of the residual
  ambiguous-exception window is a lost retry, never a duplicate dispatch.

## Capabilities

### Modified Capabilities

- `responses-api-compat`

## Impact

This is a reader-only, default-off release. With the flag unset the relay,
terminal persistence, and replay-dispatch behavior behave exactly as the
capture release: no endpoint behavior or dispatch path changes for the
default path. One schema change ships with it regardless of the flag: the
unconditional migration adds the nullable `rebind_claim_id` column to
`http_bridge_operations` and the ORM maps it, so the default path has no
recovery behavior change but does carry this additive, expand-only schema
change.