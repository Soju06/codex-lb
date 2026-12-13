## ADDED Requirements

### Requirement: Post-refresh retry exhaustion preserves the upstream reset timestamp

When a Responses streaming retry exhausts after account refresh, the proxy MUST
carry a valid numeric upstream reset timestamp in the terminal
`response.error.resets_at` and preserve the existing error code and message.

#### Scenario: Post-refresh retry exhaustion preserves the reset hint

- **GIVEN** a streaming Responses request whose post-refresh attempt fails with
  a retryable upstream error envelope carrying `resets_at`
- **AND** same-account retries are exhausted with no other account to try
- **WHEN** the proxy renders the terminal `response.failed` event
- **THEN** the event's `error.resets_at` equals the upstream timestamp
