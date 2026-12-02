## ADDED Requirements

### Requirement: Transport-end provenance requires positive evidence

Direct Python `websockets` and routed aiohttp receive errors MUST set
`transport_ended` only with transport failure, close-handshake, or closed-socket
evidence. Classified `UnicodeError` MUST NOT set it. When aiohttp `receive()`
raises, a stored heartbeat timeout MUST take precedence. A returned aiohttp
`ERROR` MUST NOT set it for `WebSocketError`, or for a missing or unknown
exception on an open socket.

#### Scenario: Decode failure on a closed socket

- **GIVEN** an upstream adapter whose receive raises a `UnicodeError`
- **WHEN** the underlying socket is closed and no stored aiohttp heartbeat timeout takes precedence
- **THEN** the adapter reports an error with `transport_ended` false

#### Scenario: Stored heartbeat timeout takes precedence

- **GIVEN** a closed aiohttp socket with a stored heartbeat timeout
- **WHEN** `receive()` raises a `UnicodeError`
- **THEN** the adapter reports the heartbeat timeout with `transport_ended` true

#### Scenario: Error without a known transport cause

- **GIVEN** an aiohttp `ERROR` message with no exception or an unrecognized local exception
- **WHEN** the socket is still open
- **THEN** `transport_ended` is false
- **AND** when the socket is closed, `transport_ended` is true

#### Scenario: Protocol error carried by a returned ERROR message

- **GIVEN** an aiohttp `ERROR` message returned by receive carrying a `WebSocketError`
- **WHEN** the socket is still open
- **THEN** `transport_ended` is false
