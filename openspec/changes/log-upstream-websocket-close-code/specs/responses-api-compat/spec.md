## ADDED Requirements

### Requirement: Upstream WebSocket close codes are logged

When the upstream WebSocket serving a streamed Responses request closes before a terminal response event, the proxy MUST log the request id and the close code. It MUST NOT log the close reason.

#### Scenario: socket closes before the response finishes

- **GIVEN** a streamed Responses request is using an upstream WebSocket
- **WHEN** the socket closes with code 1011 before a terminal response event
- **THEN** one warning records the request id and `close_code=1011`
