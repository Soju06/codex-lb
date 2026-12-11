## ADDED Requirements

### Requirement: HTTP bridge counts explicit incomplete transport reasons

For an eligible pre-response HTTP-bridge attempt, the proxy MUST count a `response.incomplete` terminal with exact `incomplete_details.reason` `stream_incomplete` and no explicit error as one retry-circuit failure, applying existing guards; two failures on a hard key can open the circuit, quarantine the key, and initiate fenced durable-anchor abandonment. Explicit errors retain precedence, neutral/unknown reasons MUST NOT count, and payloads, logs, and account health MUST remain unchanged.

#### Scenario: Reason-only stream failure
- **WHEN** an eligible HTTP-bridge attempt receives a reason-only `stream_incomplete` terminal through either raw or interpreted upstream input
- **THEN** one retry-circuit failure is recorded
- **AND** repeating its terminal does not add another failure
- **AND** its downstream payload and account-health treatment remain unchanged

#### Scenario: Two reason-only failures open the circuit and quarantine the anchor
- **WHEN** two eligible pre-response attempts on a hard session key receive reason-only `stream_incomplete` terminals
- **THEN** the retry circuit opens, the session key is quarantined with reason `retry_circuit_poisoned_anchor`, and fenced durable-anchor abandonment is initiated
- **AND** existing duplicate, eligibility, explicit-error, and unchanged-downstream guarantees remain intact

#### Scenario: Neutral reasons and explicit errors
- **WHEN** an incomplete terminal contains a neutral, unknown or missing reason, or an explicit response error
- **THEN** the existing explicit-error classification takes precedence when present
- **AND** the reason alone does not introduce a transport failure unless it is exactly `stream_incomplete`
- **AND** the request-log classification remains unchanged

#### Scenario: Existing attempt exclusions
- **WHEN** a reason-only stream failure belongs to an attempt excluded by existing circuit eligibility or duplicate guards
- **THEN** the terminal does not add a circuit failure
