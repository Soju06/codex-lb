## ADDED Requirements

### Requirement: Exact typed stream-resume terminals

CLB SHALL emit the exact public error codes `websocket_connection_limit_reached`, `websocket_service_restart`, `websocket_no_close_frame`, and `websocket_closed_before_completed_1000` for their trusted upstream terminal evidence. The DSH plugin SHALL arm a stream-resume permit only for these exact codes. Message substrings, generic 502/503, local watchdog closes, and unknown provenance SHALL remain ineligible.

#### Scenario: Trusted 1012 service restart

- **WHEN** CLB observes trusted 1012 service-restart close evidence
- **THEN** it emits `websocket_service_restart`
- **AND** the DSH plugin may arm one stream-resume permit if the complete-tool witness is absent

#### Scenario: Peer close 1000 before response.completed
- **WHEN** CLB observes trusted peer close code 1000 before `response.completed` and deterministic payload validation has not rejected the request
- **THEN** it emits `websocket_closed_before_completed_1000`
- **AND** the DSH plugin may arm one stream-resume permit if the complete-tool witness is absent

#### Scenario: No close frame after partial output

- **WHEN** CLB observes trusted no-close-frame evidence after partial output
- **THEN** it emits `websocket_no_close_frame`
- **AND** the DSH plugin may arm one stream-resume permit if the complete-tool witness is absent

#### Scenario: Attributed no-close-frame survives an identity-mismatch stop

- **WHEN** CLB has trusted no-close-frame evidence attributable to the original Chat attempt under the same transport, archive owner, and physical attempt checks as other zero-event reader terminals, and zero-event recovery stops because replacement identity cannot be preserved
- **THEN** the Chat SSE terminal retains the exact code `websocket_no_close_frame`
- **AND** CLB does not retransmit the request or promote unknown, local, or unattributed failures to that code

#### Scenario: Reader-attested terminal on the last zero-event transport

- **WHEN** the last failed transport for a recovery-enabled Chat stream has trusted allowlisted terminal evidence, and the same request object is both the reader's archive owner and its sole pending request at attribution
- **AND** that request has no reader application event, downstream visibility, or upstream response ID, and no replay wins
- **THEN** the final Chat SSE error retains that exact typed terminal without changing gateway replay admission or settlement
- **AND** stale attempts, reused or retired transports, ambiguous ownership, and local or unknown closes do not confer typed evidence on another failure

#### Scenario: Structured connection expiry

- **WHEN** the reader matches the existing structured upstream connection-expiry event to the pending Chat request
- **THEN** the existing exact `websocket_connection_limit_reached` terminal is preserved through its existing event path
- **AND** arbitrary error messages do not create that code

### Requirement: Trusted typed-code adapter

The DSH plugin SHALL own a single-route trusted `clb` adapter that preserves exact structured top-level SSE terminal codes from the configured trusted endpoint. The adapter SHALL retain the existing Chat stream semantics, header waterfall, attribution, cancellation, cleanup, and host fence. Duplicate route ownership, global fetch patching, message-text classification, and cross-request code lookup SHALL be rejected.

#### Scenario: Exact code survives the adapter
- **WHEN** the trusted SSE response contains an allowlisted top-level `error.code`
- **THEN** the same code reaches `agent/request-error`
- **AND** near-matches, message-only codes, and assistant content do not arm a permit

### Requirement: Host attempt-boundary retry

The DSH plugin SHALL allow at most one controlled re-entry for the same `agent`, `turn`, `step`, and `signal` after a trusted typed terminal. The replacement attempt SHALL start from the host's real attempt boundary and SHALL NOT stitch a new upstream response into an already-output Chat SSE stream.

#### Scenario: One controlled retry

- **WHEN** a trusted typed terminal occurs and the permit is eligible
- **THEN** exactly one replacement host request is admitted
- **AND** a second re-entry remains blocked

### Requirement: Complete-tool hard stop

Partial text, reasoning, and tool-call chunks SHALL NOT by themselves block retry. A trusted complete tool-call delivery or scheduling-handoff event SHALL block retry. The observer MUST be active from attempt start; unavailable, late, or missed observation SHALL fail closed.

#### Scenario: Lifecycle-only early close
- **WHEN** the attempt emitted only `response.created` and `response.in_progress` before a trusted typed terminal
- **THEN** the stream-resume permit is eligible if no complete-tool witness exists
- **AND** the replacement attempt starts without lifecycle or business output from the failed attempt

#### Scenario: Partial tool-call only

- **WHEN** the attempt contains partial tool-call chunks and no complete-tool witness
- **THEN** retry is eligible after stock proof of clean discard

#### Scenario: Complete tool delivered

- **WHEN** a complete tool call is delivered or handed off before the terminal
- **THEN** no retry is dispatched

### Requirement: Authoritative completed-tool evidence

CLB SHALL create completed-tool evidence only from trusted `response.output_item.done` events for supported function-call items. On a typed stream-resume error, CLB SHALL include `error.completed_tools` entries with exact `call_id`, `item_type`, `name`, and `arguments`. Parseable deltas, finish reasons, bare block ends, and journal records SHALL NOT be treated as completion evidence.

The trusted adapter SHALL validate each entry and materialize the complete tool block through the host assembler before preserving the same-attempt typed failure. It SHALL NOT schedule or execute the tool on the failed attempt. Missing, malformed, duplicate, unsupported, or contradictory evidence SHALL fail closed.

#### Scenario: Complete tool precedes typed terminal
- **WHEN** a trusted `response.output_item.done` function call precedes a typed stream-resume terminal
- **THEN** CLB includes the completed tool in `error.completed_tools`
- **AND** the adapter materializes it before the same-attempt typed failure
- **AND** the observer blocks retry and no tool is scheduled or executed

#### Scenario: Partial tool without completion evidence
- **WHEN** only partial tool-call deltas exist and no `response.output_item.done` evidence exists
- **THEN** no completed-tool evidence is emitted
- **AND** the partial-tool stream-resume path remains eligible after clean-discard proof

### Requirement: Bounded combined recovery

The controlled replacement HTTP request SHALL set zero-event allowance to 0. Without quota rejection or account switching, the original send plus zero-event and stream-resume recovery SHALL dispatch at most three physical sends.

#### Scenario: Combined recovery

- **WHEN** the first HTTP request uses its zero-event retry and then receives a trusted stream-resume terminal
- **THEN** the replacement HTTP request carries zero-event `retries=0`
- **AND** no fourth physical send is dispatched by these mechanisms
