## ADDED Requirements

### Requirement: Stale-anchor replay generation suppression is a local pre-dispatch refusal

When the HTTP bridge refuses a verified stale-anchor replay because its
captured retry-circuit generation can no longer be claimed, the proxy MUST
record that refusal as a local pre-dispatch refusal. The refusal MUST keep its
503 status, its `upstream_request_timeout` code, its message, and its
`Retry-After` value, and the replay MUST NOT be enqueued or sent upstream. A
native Codex client MUST receive this refusal as an error rather than a
committed `200` with zero bytes and no terminal event.

#### Scenario: A suppressed stale-anchor replay reaches a native client

- **GIVEN** a native Codex HTTP bridge turn whose verified stale-anchor replay
  is about to be dispatched
- **AND** another request has advanced the retry-circuit generation the replay
  captured
- **WHEN** the replay reaches its dispatch check
- **THEN** the proxy refuses it as 503 `upstream_request_timeout` with
  `Retry-After`
- **AND** the refusal is recorded as a local pre-dispatch refusal
- **AND** no upstream frame is sent for the replay
