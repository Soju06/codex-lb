## Why

On a follow-up with `previous_response_id`, Codex Desktop can supply a new visualization state as a call and its result. Treating that call as a replay leaves an output that upstream cannot match to any call.

## What Changes

- Keep the matching visualization call at the replay trim boundary on WebSocket and HTTP bridge follow-ups.
- Continue trimming earlier replay items and ordinary echoed calls.

## Capabilities

### Modified Capabilities

- `responses-api-compat`: Preserve client visualization state when trimming explicit continuations.

## Impact

Native and `/v1/responses` request forwarding only. No new settings, storage, or routing changes.
