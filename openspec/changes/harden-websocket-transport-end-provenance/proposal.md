## Why

The frame-less drop classification from `keep-frameless-midstream-drops-account-neutral`
relies on `UpstreamWebSocketMessage.transport_ended`. Three gaps remain in how
adapters set it, and the native helper contract it depends on is documented only
in code.

- A receive-side decode failure (`UnicodeError`) is a peer protocol violation,
  but adapters reported it as an ended transport. With no close code it would
  then be counted as a frame-less, account-neutral drop.
- An aiohttp `ERROR` with a missing or unrecognized exception does not show
  that the socket ended.
- The native helper WebSocket wire contract (events, close provenance, failure
  phases) had no written description.

## What Changes

- Receive-side decode errors do not set `transport_ended`.
- An aiohttp `ERROR` returned by receive with no known transport cause requires
  an observably closed socket; decode failures and the `WebSocketError` it
  carries are excluded even then.
- The helper WebSocket protocol is described as implemented in `context.md`.

## Impact

Internal adapter classification only. No external API, setting, schema,
migration, retry or routing change. Errors without transport-end evidence keep
their existing account-health treatment instead of becoming neutral.
