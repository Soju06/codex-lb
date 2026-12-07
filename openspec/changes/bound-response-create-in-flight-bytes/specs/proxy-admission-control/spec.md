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
completion, failure, connect failure, cancellation, or generator close.
The release MUST happen synchronously before any awaited stream cleanup
runs, so a failing or cancelled cleanup cannot strand the reservation.
The estimate MUST count the bytes `json.dumps(..., ensure_ascii=True)`
produces for every string value and dict key, including escaping of
non-ASCII characters, quotes, backslashes, control characters, and DEL.
The estimate MUST NOT scan large ASCII payloads with a per-character
Python loop: ordinary ASCII runs MUST be counted with C-level scanning,
so sizing a 13 MiB base64 payload does not block the event loop.
Admission is evaluated on the estimated unslimmed payload: a request whose
estimated bytes exceed the total budget is rejected even if slimming would
reduce it below the per-request cap — this is intentional, so admission
never requires building the payload copies. When a single request alone
exceeds the total budget, the 429 MUST tell the client to reduce the
request instead of retrying it unchanged. A request that is refused MUST
not pay for a full payload serialization first: the upstream-payload trace
serialization for the websocket path MUST happen only after the budget
admits the request. Closing the outer stream MUST close the inner
websocket stream synchronously, so the reservation is freed by the close
itself and not by the event loop's async-generator finalizer.

This requirement covers the non-bridge upstream websocket stream path
(`_stream_responses_via_websocket`). The HTTP bridge path
(`app/modules/proxy/_service/http_bridge/`) is explicitly out of scope
for this change: bridge sends hold one `response.create` at a time per
session behind the per-session response-create gate and the per-account
lease. Payloads over the websocket transport budget bypass the bridge
only when their selected upstream transport is websocket: under auto
transport an oversized request selects HTTP (`_resolve_stream_transport`
returns `"http"` above the websocket transport budget) and never enters
this budgeted path. A process-wide byte lease for bridge sends needs a
lease-lifetime design across durable replay, retry, and session handoff,
which is follow-up work, not this change.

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

#### Scenario: An oversized auto-transport request selects HTTP, not the budgeted websocket path

- **GIVEN** auto transport is configured and a `response.create` request
  estimates above the websocket transport budget
- **WHEN** the upstream transport is resolved
- **THEN** `"http"` is selected
- **AND** no in-flight byte budget is held for the request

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

#### Scenario: Non-ASCII payloads reserve their escaped size

- **GIVEN** a `response.create` request carrying non-ASCII text
- **WHEN** it is admitted
- **THEN** the reserved bytes equal the exact serialized size, counting the `\uXXXX` escapes `ensure_ascii` produces

#### Scenario: A request that would slim under the cap is still refused when its unslimmed estimate exceeds the total budget

- **GIVEN** the in-flight budget is empty
- **WHEN** a `response.create` request arrives whose estimated unslimmed bytes exceed the total budget, even though slimming its historical images would bring it under the per-request cap
- **THEN** it is rejected with `429` and code `response_create_bytes_budget_exceeded`
- **AND** the error tells the client the single request exceeds the total budget and to reduce the request instead of retrying it unchanged

#### Scenario: A refused request is not serialized for tracing first

- **GIVEN** upstream-payload tracing is enabled
- **WHEN** a `response.create` request arrives whose estimated bytes exceed the remaining budget
- **THEN** it is rejected with `429` and code `response_create_bytes_budget_exceeded`
- **AND** no upstream-payload trace entry is logged for the refused request

#### Scenario: An admitted request still logs its upstream payload

- **GIVEN** upstream-payload tracing is enabled
- **WHEN** a `response.create` request is admitted by the budget
- **THEN** its upstream payload is logged once the reservation is held

#### Scenario: Closing the stream frees its bytes synchronously

- **GIVEN** a `response.create` stream held bytes from the budget
- **WHEN** the consumer closes the stream after receiving an event
- **THEN** its bytes are released before the close returns
- **AND** a later request of the same size is admitted without waiting for the async-generator finalizer

#### Scenario: The HTTP bridge path is out of scope for this budget

- **GIVEN** a `response.create` request is routed through the HTTP bridge
- **WHEN** it is sent upstream
- **THEN** it is not charged against this in-flight byte budget
- **AND** it is still bounded by the per-session response-create gate, the per-account lease, and the per-request websocket transport budget that bypasses the bridge for oversized payloads
