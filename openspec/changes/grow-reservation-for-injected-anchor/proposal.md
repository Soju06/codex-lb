## Why

The HTTP route reserves API-key usage from the client's body before the
bridge runs. When the bridge then injects its own `previous_response_id`
(a fresh reattach to the durable session's latest response, a session-level
anchor, or a submit-time anchor advance), the upstream input becomes opaque.
Admission would have reserved the conservative anchored budget for that
frame, but the persisted reservation keeps the smaller self-contained
estimate until settlement (#2090).

## What Changes

- Add a service-level reservation extension that grows each live reservation
  item to the new budget, within the limit's remaining room, and never
  shrinks it.
- Grow the bridge request's reservation once every anchor injection is done
  and before the frame is dispatched upstream.
- Refresh the in-memory request budget when the submit path advances the
  anchor, so the account-lease estimate sees the same budget.

## Capabilities

### Modified Capabilities

- `api-keys`: a continuation anchor injected by the HTTP bridge grows the
  API-key reservation before dispatch.
