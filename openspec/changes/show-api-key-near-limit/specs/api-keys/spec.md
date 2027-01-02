## ADDED Requirements

### Requirement: API key table warns before a limit refuses requests

The API key table MUST show `Near limit` for an active key when any current limit is at 90% or more of its maximum, and `Limit reached` when any is at 100% or more. `Limit reached` MUST take precedence. Limits whose reset time has passed and disabled keys MUST NOT produce a badge. The state MUST be readable as text, not only as a color.

#### Scenario: One of several limits is nearly used

- **GIVEN** an active key with one limit at 20% and another at 95%
- **WHEN** an operator opens the API key table
- **THEN** the key shows `Near limit`

#### Scenario: A limit is used up

- **GIVEN** an active key with a limit at 100%
- **WHEN** an operator opens the API key table
- **THEN** the key shows `Limit reached`

#### Scenario: The window has already reset

- **GIVEN** a limit at 100% whose reset time has passed
- **WHEN** an operator opens the API key table
- **THEN** that limit produces no badge
