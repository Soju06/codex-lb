# proxy-admission-control Delta

## ADDED Requirements

### Requirement: In-flight response.create bytes are capped on the upstream websocket path

The proxy MUST enforce a process-wide cap on serialized `response.create`
bytes held in flight across concurrent upstream websocket streams, in
addition to the per-request cap and the count-based response-create gate.
The cap MUST be four times the per-request serialized cap
(`RESPONSE_CREATE_IN_FLIGHT_MAX_BYTES` = 4 x
`UPSTREAM_RESPONSE_CREATE_MAX_BYTES`). A stream MUST acquire its estimated
serialized bytes before the payload copies are made, MUST adjust the
reservation to the exact serialized size once the payload is prepared, and
MUST release the reservation when the stream ends, whether it ends by
completion, failure, connect failure, or generator close.

#### Scenario: Concurrent large requests are rejected before the copies are made

- **GIVEN** the in-flight budget is fully held by an in-flight
  `response.create` stream
- **WHEN** a second `response.create` request arrives whose estimated bytes
  exceed the remaining budget
- **THEN** it is rejected before the payload is serialized or copied
- **AND** the response status is `429`
- **AND** the response includes `Retry-After`
- **AND** the error payload identifies the failure as local proxy overload
  with code `response_create_bytes_budget_exceeded`
- **AND** no upstream connection is opened for the rejected request

#### Scenario: A completed stream frees its bytes for the next request

- **GIVEN** a `response.create` stream held bytes from the budget
- **WHEN** the stream ends
- **THEN** its bytes are released
- **AND** a later request of the same size is admitted

#### Scenario: A connect failure frees its bytes

- **GIVEN** a `response.create` request acquired budget bytes
- **WHEN** the upstream websocket connect fails
- **THEN** its bytes are released
- **AND** a later request of the same size is admitted
