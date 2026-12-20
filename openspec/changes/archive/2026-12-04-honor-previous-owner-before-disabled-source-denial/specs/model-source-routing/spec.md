## ADDED Requirements

### Requirement: Recorded Responses ownership precedes disabled-source denial

The HTTP Responses endpoints MUST preserve a recorded subscription owner for a previous response before returning model_source_disabled. If ownership lookup fails, they MUST return the ordinary sanitized owner lookup error.

#### Scenario: Recorded subscription anchor for a disabled source model

- **GIVEN** a recorded owner for a previous response and a disabled source claiming the requested model
- **WHEN** a client continues that response
- **THEN** the request stays on its subscription path
