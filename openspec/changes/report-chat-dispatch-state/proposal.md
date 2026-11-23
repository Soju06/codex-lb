## Why

A Chat caller cannot distinguish a local failure before dispatch from a WebSocket failure after transmission. An acknowledgement deadline or a peer close cannot establish safe replay.

## What Changes

- Add opt-in, versioned dispatch metadata to HTTP and SSE terminal errors from the local Chat WebSocket bridge.
- Allow a compatible DSH route to retry at most once, only after explicit confirmation of a transient failure before dispatch.
- Preserve existing error fields, partial output, gateway recovery rules and behavior outside the opt-in.

## Capabilities

### Modified Capabilities

- chat-completions-compat: Report dispatch evidence without authorizing ambiguous replay.

## Impact

Local Chat bridge and DSH OpenAI Chat adapter and retry policy. No production rollout, database migration, timeout change or change to gateway replay policy.
