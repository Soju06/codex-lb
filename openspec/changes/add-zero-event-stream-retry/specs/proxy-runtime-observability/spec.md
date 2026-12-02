## ADDED Requirements

### Requirement: Zero-event stream retry decisions are observable

When CLB evaluates or performs an opted-in zero-event stream retry, the service MUST emit bounded structured logs for the retry decision and final outcome. Each log MUST include the ingress request id, failure kind (`peer_1011` or `no_close_frame`), close origin, close code, physical attempt number, monotonic application-event witness, downstream business-yield witness, retry outcome, and a low-cardinality stop reason when applicable. Logs MUST NOT include prompt content, request bodies, raw headers, API keys, proxy credentials, account tokens, or full upstream error payloads.

#### Scenario: Eligible failure starts a replacement

- **WHEN** CLB accepts an opted-in typed zero-event failure for retry
- **THEN** one decision log records the failure kind, close provenance, zero application-event witness, no business yield, and `retry_outcome="retried"`
- **AND** the replacement runs under the same ingress request id

#### Scenario: Retry succeeds or stops

- **WHEN** the logical request settles after a zero-event retry
- **THEN** one outcome log records `succeeded`, `exhausted`, `cancelled`, `deadline`, or the specific ineligible stop reason
- **AND** no intermediate error is exposed or persisted for a successful logical request

#### Scenario: Heartbeat-only stream remains eligible

- **GIVEN** an opted-in attempt emitted only SSE keepalive comments before an otherwise eligible typed failure
- **WHEN** CLB logs the retry decision
- **THEN** the application-event and business-yield witnesses remain false
- **AND** the log identifies the typed failure category rather than a generic 502
