## ADDED Requirements

### Requirement: Registered turn-state ownership precedes HTTP Responses source routing

HTTP Responses source routing MUST use the subscription owner registered for the request’s turn-state token, including when the request has no previous response ID. The lookup MUST respect the API key scope.

#### Scenario: Registered turn state with a source model

- **GIVEN** a registered turn-state owner and a source model
- **WHEN** a Responses request supplies that token without a previous response ID
- **THEN** the subscription owner receives the request even if the source is disabled
