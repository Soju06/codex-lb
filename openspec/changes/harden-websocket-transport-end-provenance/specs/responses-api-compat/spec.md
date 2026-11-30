## ADDED Requirements

### Requirement: Transport-end provenance requires positive evidence

An upstream WebSocket adapter MUST set `transport_ended` on an error-kind message
only when it has positive evidence that the upstream transport ended: a
connection-level exception, a close handshake, or an observably closed socket. A
receive-side decode failure MUST NOT set `transport_ended`. An error with no
exception MUST NOT set it unless the socket is observably closed. Messages
without that evidence MUST retain their existing account-health treatment.

#### Scenario: Decode failure on a closed socket

- **GIVEN** an upstream adapter whose receive raises a `UnicodeError`
- **WHEN** the underlying socket is already closed
- **THEN** the adapter reports an error with `transport_ended` false

#### Scenario: Error without a named cause

- **GIVEN** an aiohttp `ERROR` message that carries no exception
- **WHEN** the socket is still open
- **THEN** `transport_ended` is false
- **AND** when the socket is closed, `transport_ended` is true
