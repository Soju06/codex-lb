## ADDED Requirements

### Requirement: Transport-end provenance requires positive evidence

An upstream WebSocket adapter MUST set `transport_ended` on an error-kind message
only with positive evidence: a known transport failure, close-handshake evidence,
or an observably closed socket. Receive-side decode failures and aiohttp
`WebSocketError` MUST NOT set it, even on a closed socket. An aiohttp `ERROR`
with no exception or an unrecognized exception MUST NOT set it on an open
socket. Messages without transport-end evidence MUST retain their existing
account-health treatment.

#### Scenario: Decode failure on a closed socket

- **GIVEN** an upstream adapter whose receive raises a `UnicodeError`
- **WHEN** the underlying socket is already closed
- **THEN** the adapter reports an error with `transport_ended` false

#### Scenario: Error without a known transport cause

- **GIVEN** an aiohttp `ERROR` message with no exception or an unrecognized local exception
- **WHEN** the socket is still open
- **THEN** `transport_ended` is false
- **AND** when the socket is closed, `transport_ended` is true
