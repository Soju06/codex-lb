## Why

During a blue-green drain, an HTTP bridge owner can reject an owner-forwarded
request with `bridge_drain_active` before accepting it upstream. The origin
may retry session/thread bootstrap requests locally, but only when the owner
provably refused before dispatch and the local claim cannot replace a live
foreign lease.

## What Changes

- Require the existing trusted pre-dispatch refusal marker for a receiver's
  `bridge_drain_active` rejection. An unmarked response is not dispatch proof.
- Allow local bootstrap rebind for session/thread keys only, and only when
  no live foreign lease blocks the claim. Requests with an incoming turn-state
  header keep the owner's retryable 503 even if they carry a fallback header.
- Keep previous-response continuations excluded from this bootstrap path.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `sticky-session-operations`: draining owner-forward rejection can recover
  locally only when the owner did not accept the request upstream.
