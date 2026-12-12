# proxy-admission-control Delta

## ADDED Requirements

### Requirement: In-flight response.create bytes are capped on the upstream websocket path

The proxy MUST cap aggregate serialized `response.create` bytes held in flight across upstream websocket streams at `RESPONSE_CREATE_IN_FLIGHT_MAX_BYTES` (`4 * UPSTREAM_RESPONSE_CREATE_MAX_BYTES`). Streams MUST acquire estimated unslimmed bytes before copying payloads, keep at least that reservation until exit while original payload references remain, and adjust upward if needed; single oversized requests MUST return `429`.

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

#### Scenario: A request that would slim under the cap is still refused when its unslimmed estimate exceeds the total budget

- **GIVEN** the in-flight budget is empty
- **WHEN** a `response.create` request arrives whose estimated unslimmed bytes exceed the total budget, even though slimming its historical images would bring it under the per-request cap
- **THEN** it is rejected with `429` and code `response_create_bytes_budget_exceeded`
- **AND** the error tells the client the single request exceeds the total budget and to reduce the request instead of retrying it unchanged

#### Scenario: A slimmed stream retains its unslimmed reservation while original payload references remain held

- **GIVEN** forced websocket transport is used and a `response.create` request passes admission and slims its historical images before send
- **WHEN** the stream remains active with original payload references still retained
- **THEN** the stream retains at least its unslimmed reservation until stream exit
- **AND** overlapping requests that exceed the remaining unslimmed budget are rejected with `429` and code `response_create_bytes_budget_exceeded`

### Requirement: In-flight byte estimation and trace serialization avoid unbudgeted work

The byte estimate MUST count `json.dumps(..., ensure_ascii=True)` escaped bytes (non-ASCII, quotes, backslashes, control chars, DEL) using C-level scanning for ordinary ASCII runs rather than a per-character Python loop. Upstream-payload trace serialization on the websocket path MUST execute only after the budget admits the request.

#### Scenario: Non-ASCII payloads reserve their escaped size

- **GIVEN** a `response.create` request carrying non-ASCII text
- **WHEN** it is admitted
- **THEN** the reserved bytes equal the exact serialized size, counting the `\uXXXX` escapes `ensure_ascii` produces

#### Scenario: A refused request is not serialized for tracing first

- **GIVEN** upstream-payload tracing is enabled
- **WHEN** a `response.create` request arrives whose estimated bytes exceed the remaining budget
- **THEN** it is rejected with `429` and code `response_create_bytes_budget_exceeded`
- **AND** no upstream-payload trace entry is logged for the refused request

#### Scenario: An admitted request still logs its upstream payload

- **GIVEN** upstream-payload tracing is enabled
- **WHEN** a `response.create` request is admitted by the budget
- **THEN** its upstream payload is logged once the reservation is held

### Requirement: In-flight response.create byte reservations release synchronously on every exit

A stream MUST release its reservation synchronously before any awaited cleanup when it ends by completion, failure, connect failure, cancellation, or generator close. Closing the outer stream MUST close the inner websocket stream synchronously so release does not wait for the event loop's async-generator finalizer.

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

#### Scenario: A cancelled connect frees its bytes

- **GIVEN** a `response.create` request acquired budget bytes
- **WHEN** the request is cancelled while the upstream websocket connect is in flight
- **THEN** its bytes are released synchronously, not only when the lease is garbage-collected
- **AND** a later request of the same size is admitted

#### Scenario: A failing stream cleanup frees its bytes

- **GIVEN** a `response.create` stream held bytes from the budget
- **WHEN** the stream ends and its awaited cleanup raises
- **THEN** its bytes are released before the cleanup runs
- **AND** a later request of the same size is admitted

#### Scenario: Closing the stream frees its bytes synchronously

- **GIVEN** a `response.create` stream held bytes from the budget
- **WHEN** the consumer closes the stream after receiving an event
- **THEN** its bytes are released before the close returns
- **AND** a later request of the same size is admitted without waiting for the async-generator finalizer

### Requirement: Oversized requests and HTTP bridge requests bypass the websocket byte budget

This cap MUST apply only to the non-bridge `_stream_responses_via_websocket` path. `app/modules/proxy/_service/http_bridge/` is excluded (bounded by per-session gate, per-account lease, and per-request cap; a bridge-wide lease across replay/retry/handoff is follow-up work). Payloads over the websocket budget MUST bypass the bridge before transport selection and select `"http"` under auto transport.

#### Scenario: An oversized auto-transport request selects HTTP, not the budgeted websocket path

- **GIVEN** auto transport is configured and a `response.create` request
  estimates above the websocket transport budget
- **WHEN** the upstream transport is resolved
- **THEN** `"http"` is selected
- **AND** no in-flight byte budget is held for the request

#### Scenario: The HTTP bridge path is out of scope for this budget

- **GIVEN** a `response.create` request is routed through the HTTP bridge
- **WHEN** it is sent upstream
- **THEN** it is not charged against this in-flight byte budget
- **AND** it is still bounded by the per-session response-create gate, the per-account lease, and the per-request websocket transport budget that bypasses the bridge for oversized payloads
