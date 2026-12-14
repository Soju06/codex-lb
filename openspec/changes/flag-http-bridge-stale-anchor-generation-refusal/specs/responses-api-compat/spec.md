## ADDED Requirements

### Requirement: Stale-anchor replay generation suppression is a local pre-dispatch refusal

When the HTTP bridge refuses a verified stale-anchor replay because its
captured retry-circuit generation can no longer be claimed, the proxy MUST
record that refusal as a local pre-dispatch refusal. The raised error MUST keep
its 503 status, its `upstream_request_timeout` code, its message, and its
`Retry-After` value, and the replay MUST NOT be enqueued or sent upstream.
Delivery to native clients follows the existing local refusal rule.

#### Scenario: A suppressed stale-anchor replay is recorded as a local refusal

- **GIVEN** a native Codex HTTP bridge turn whose verified stale-anchor replay
  is about to be dispatched
- **AND** another request has advanced the retry-circuit generation the replay
  captured
- **WHEN** the replay reaches its dispatch check
- **THEN** the proxy raises a 503 `upstream_request_timeout` error carrying the
  `Retry-After` value
- **AND** the error is recorded as a local pre-dispatch refusal
- **AND** no upstream frame is sent for the replay

#### Scenario: A forwarded suppression keeps its Retry-After

- **GIVEN** the suppression is raised on the owner instance of a forwarded turn
- **WHEN** the origin instance rebuilds the owner's error response
- **THEN** the rebuilt error carries the owner's `Retry-After` value
- **AND** the error the owner forward raises to the origin's service keeps
  that value
