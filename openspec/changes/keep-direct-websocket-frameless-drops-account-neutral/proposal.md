## Why

A direct Responses WebSocket turn whose upstream socket dies without a close
frame is charged to the serving account as a transient `stream_incomplete`
failure. The HTTP bridge already treats the same ending as account-neutral.
The extra error count backs the account off and can strand continuity-bound
follow-ups. Refs #2081 (part 1).

## What Changes

- A terminal direct WebSocket ending with transport-end provenance and no
  upstream-authored close frame no longer writes account error-health.
- The request still fails as `stream_incomplete`. Replay rules are unchanged.
- Protocol errors and upstream-authored non-clean close frames are still
  penalized.

## Impact

Affects `/v1/responses` and `/backend-api/codex/responses` over WebSocket. No
API, setting, schema or migration change. Unlike the HTTP bridge, the direct
path gets no windowed account-drain signal for repeated eventless drops.
