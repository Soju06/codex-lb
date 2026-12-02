## ADDED Requirements

### Requirement: Streaming Chat may retry an exact connection-limit terminal once at the host attempt boundary

For streaming subscription Chat on the local HTTP bridge, the DSH client MAY retry exactly once when CLB surfaces the trusted terminal code `websocket_connection_limit_reached`. The retry MUST use the host's real attempt boundary and MUST NOT concatenate a replacement upstream response into an already-output ordinary Chat SSE stream. The retry MUST be keyed to the same agent, turn, step, and signal, and MUST be independent of the standalone zero-event retry contract. The replacement HTTP request MUST disable any new zero-event allowance. For the failure sequence without additional quota rejection or account switching, the original send plus the two recovery mechanisms adds at most two sends (three total); existing quota-rejection and account-switching paths remain outside this count and MUST NOT be disabled.

The client MUST arm the retry only from the exact typed code. Message substrings, generic HTTP 502, local watchdog closes, no-close-frame failures, and zero-event transport failures MUST NOT qualify. Partial text, reasoning, and tool-call chunks MUST NOT by themselves block retry. A complete tool call delivered or handed off for execution MUST block retry. The complete-tool witness MUST come from a trusted host event that is proven active from the start of the attempt. A confirmed absence of that witness is eligible; an unavailable, late-attached, or missed observer is unknown and MUST fail closed. Absence of a journal entry, parseable JSON, or chunk-end alone is insufficient.

CLB MUST retire the expired socket and allow the replacement request to open a fresh WebSocket. Cancellation, a second same-code terminal, another request, or another provider MUST NOT consume an additional retry.

#### Scenario: Partial attempt retries through a clean host attempt

- **GIVEN** a streaming Chat attempt emitted partial text, reasoning, or tool-call chunks and no complete tool call was delivered
- **WHEN** CLB returns the exact `websocket_connection_limit_reached` terminal
- **THEN** the DSH client dispatches one new host attempt for the same request
- **AND** the new attempt discards the partial blocks rather than stitching them into the prior SSE stream

#### Scenario: Complete tool delivery blocks retry

- **GIVEN** the host observed a complete tool call delivered or handed off for execution
- **WHEN** the connection-limit terminal arrives
- **THEN** the DSH client does not retry

#### Scenario: Generic lookalike errors remain ineligible

- **WHEN** an error merely contains the connection-limit message text, or is a generic 502, local watchdog close, no-close-frame failure, or zero-event transport error
- **THEN** the connection-limit retry permit is not armed

#### Scenario: Unavailable tool-delivery observation fails closed

- **GIVEN** the host cannot prove that complete-tool delivery observation was active from the start of the attempt
- **WHEN** the connection-limit terminal arrives
- **THEN** the DSH client does not retry

#### Scenario: Combined retry budget is bounded

- **GIVEN** the first HTTP request used its standalone zero-event retry
- **WHEN** the connection-limit host retry dispatches the replacement HTTP request
- **THEN** the replacement request has zero-event allowance 0
- **AND** this failure sequence dispatches the original send plus at most two recovery sends
- **AND** existing quota-rejection and account-switching paths remain unchanged

#### Scenario: One-shot permit isolation

- **WHEN** the request is cancelled, the same terminal occurs twice, another request starts, or another provider fails
- **THEN** no additional connection-limit retry is dispatched
