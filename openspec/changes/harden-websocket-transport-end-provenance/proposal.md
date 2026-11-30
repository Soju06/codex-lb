## Why

The frame-less drop classification from `keep-frameless-midstream-drops-account-neutral`
relies on `UpstreamWebSocketMessage.transport_ended`. Three gaps remain in how
adapters set it, and the native helper contract it depends on is documented only
in code.

- A receive-side decode failure (`UnicodeError`) is a peer protocol violation,
  but adapters reported it as an ended transport. With no close code it would
  then be counted as a frame-less, account-neutral drop.
- An aiohttp `ERROR` message with no exception does not say who ended the
  socket. It was treated as an ended transport.
- The native helper WebSocket wire contract (events, close provenance, failure
  phases) had no written description.

## What Changes

- Decode errors never set `transport_ended`, in the WebSockets, aiohttp and
  routed adapters.
- An aiohttp `ERROR` without an exception sets `transport_ended` only when the
  socket is observably closed.
- The helper WebSocket protocol is described as implemented in `context.md`.

## Impact

Internal adapter classification only. No external API, setting, schema,
migration, retry or routing change. Decode errors and unknown-origin errors
keep their existing account-health treatment instead of becoming neutral.
