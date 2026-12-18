## Why

The frame-less drop classification from `keep-frameless-midstream-drops-account-neutral`
relies on `UpstreamWebSocketMessage.transport_ended`. Three gaps remain in how
adapters set it, and the native helper contract it depends on is documented only
in code.

- A `UnicodeError` raised by the direct adapter's `recv` is a decode failure,
  not evidence the socket ended. With no close code such a drop is counted
  frame-less and account-neutral.
- An aiohttp `ERROR` with a missing or unrecognized exception does not show
  that the socket ended.
- The native helper WebSocket wire contract (events, close provenance, failure
  phases) had no written description.

## What Changes

- A `UnicodeError` raised by receive, or carried on an `ERROR` message it
  returns, does not set `transport_ended`.
- An aiohttp `ERROR` returned by receive with no known transport cause requires
  an observably closed socket; decode failures and the `WebSocketError` it
  carries are excluded even then.
- The helper WebSocket protocol is described as implemented in `context.md`.

## Impact

Internal adapter classification only. No external API, setting, schema,
migration, retry or routing change. No policy change to health or settlement
and no blanket health or neutral outcome: a returned aiohttp `ERROR` with a
missing or unrecognized exception on an open socket no longer marks
`transport_ended`, so it can take the existing non-transport drop treatment
when that treatment's existing gates apply.
