## ADDED Requirements

### Requirement: WebSocket close 1009 is terminal and account-neutral

On upstream WebSocket close 1009, the HTTP bridge and direct relay MUST report
`payload_too_large` for pending Responses work without replay, account
exclusion, rotation, or health penalties. They MUST settle reservations,
release response-create ownership, retire the socket, and honor explicit
request-state overrides.

#### Scenario: Single account rejects the message size

- **WHEN** the only selected account closes 1009 before response.created
- **THEN** the client receives payload_too_large without another dispatch or a no_accounts replacement
- **AND** a following valid request can select that same account

#### Scenario: Error envelope before and after commitment

- **WHEN** close 1009 occurs before HTTP commitment
- **THEN** the bridge MUST return HTTP 400 with `type=invalid_request_error` and `param=input`
- **AND** after HTTP commitment the bridge MUST use the terminal SSE error contract
- **AND** the direct WebSocket relay MUST use its existing terminal error envelope

#### Scenario: Close after output

- **WHEN** upstream closes 1009 after response creation or visible output
- **THEN** exactly one terminal size error is delivered without replaying the turn
- **AND** already-delivered output is not duplicated

#### Scenario: A replacement socket reports close 1009

- **WHEN** the direct relay's security-work retry receives close 1009 on the replacement socket
- **THEN** it MUST report the replacement socket's size rejection instead of the previous attempt's authorization error

#### Scenario: Other disconnects are unchanged

- **WHEN** the adapter exposes 1000, 1006, another close code, or no close code
- **THEN** this exception does not replace the existing retry and error classification
