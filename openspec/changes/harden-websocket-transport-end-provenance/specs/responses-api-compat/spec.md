## ADDED Requirements

### Requirement: Transport-end provenance requires positive evidence

For direct Python `websockets` and routed aiohttp receive errors, adapters
MUST set `transport_ended` only for known transport failures, close-handshake
evidence, or an observably closed socket. Receive-side decode failures
(`UnicodeError`) MUST NOT set it. A returned aiohttp `ERROR` MUST NOT set it
when it carries `WebSocketError`, or when the socket is open and the exception
is missing or unknown.

#### Scenario: Decode failure on a closed socket

- **GIVEN** an upstream adapter whose receive raises a `UnicodeError`
- **WHEN** the underlying socket is already closed
- **THEN** the adapter reports an error with `transport_ended` false

#### Scenario: Error without a known transport cause

- **GIVEN** an aiohttp `ERROR` message with no exception or an unrecognized local exception
- **WHEN** the socket is still open
- **THEN** `transport_ended` is false
- **AND** when the socket is closed, `transport_ended` is true

#### Scenario: Protocol error carried by a returned ERROR message

- **GIVEN** an aiohttp `ERROR` message returned by receive carrying a `WebSocketError`
- **WHEN** the socket is still open
- **THEN** `transport_ended` is false
