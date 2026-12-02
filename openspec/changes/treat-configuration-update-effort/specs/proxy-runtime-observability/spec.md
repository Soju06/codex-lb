# proxy-runtime-observability Delta

## ADDED Requirements

### Requirement: Request logs persist the effective client reasoning effort

Responses, compact, and WebSocket request logs MUST store the wire-safe form
of the configured effort in `request_logs.reasoning_effort`. Use the enforced
effort, otherwise the last non-blank `configuration_update` effort, otherwise
the effort selected by the model alias or request-level field. If no
configured effort is available, persist the request-level value unchanged.

#### Scenario: Mid-conversation update is the logged effort

- **WHEN** a Responses request keeps `reasoning.effort: "none"` at request level
  and carries `{"type": "configuration_update", "reasoning": {"effort": "high"}}`
- **THEN** the persisted request-log row stores `reasoning_effort = "high"`

#### Scenario: Last update wins

- **WHEN** a request carries configuration updates for `low` and then `medium`
- **THEN** the persisted request-log row stores `reasoning_effort = "medium"`

#### Scenario: Forwarded requests preserve the effective logged effort

- **WHEN** a receiving bridge reparses a forwarded Responses request whose
  last update selects a different effort from its request-level field
- **THEN** its log uses the last update's wire-safe effort
- **AND** its request-level field remains as forwarded

#### Scenario: Enforced effort is the logged effort

- **GIVEN** an API key with an enforced reasoning effort
- **WHEN** a Responses request carries a different request-level effort but
  has no explicit configuration update effort that conflicts with the key
- **THEN** the persisted request-log row stores the enforced effort
- **AND** the upstream payload carries the same enforced effort

#### Scenario: Conflicting configuration updates are rejected

- **GIVEN** an API key with an enforced reasoning effort
- **WHEN** a Responses request carries a configuration update with a conflicting effort
- **THEN** the proxy returns HTTP 403 with code `reasoning_effort_not_allowed`
- **AND** it sends no request upstream

#### Scenario: Requests without updates keep the request-level value

- **WHEN** a Responses request carries no configuration update item and no
  effort-bearing alias
- **THEN** the persisted request-log row stores the request-level effort
  unchanged

#### Scenario: Client-plane aliases are logged in wire form

- **WHEN** the configured effort is `ultra`
- **THEN** the persisted request-log row stores `reasoning_effort = "max"`

#### Scenario: Unsupported configured effort is logged in wire form

- **WHEN** the configured effort is `minimal` and upstream requires the fallback
- **THEN** the persisted request-log row stores the fallback value
