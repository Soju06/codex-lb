## ADDED Requirements

### Requirement: TOTP normalization accepts only ASCII digits

The system SHALL reject TOTP input containing any non-ASCII decimal digit
before applying formatting normalization. The normalized code MUST contain
exactly six ASCII digits; invalid input MUST be rejected without raising a
server error. Formatting tolerance, time-window verification, and replay
protection MUST remain intact.

#### Scenario: Unicode digits do not crash setup or verification

- **GIVEN** an eligible password-authenticated session
- **WHEN** TOTP setup confirmation or configured TOTP verification receives input containing any non-ASCII decimal digit
- **THEN** the endpoint returns HTTP 400 with error code `invalid_totp_code`
- **AND** no TOTP enrollment or replay counter is advanced

#### Scenario: Formatted ASCII code remains valid

- **WHEN** a current, unused ASCII TOTP code contains spaces or hyphens
- **THEN** verification succeeds after existing formatting normalization
