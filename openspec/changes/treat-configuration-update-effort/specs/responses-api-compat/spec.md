# responses-api-compat Delta

## MODIFIED Requirements

### Requirement: API-key reasoning allowlists reject disallowed explicit efforts

An API key's non-null `allowedReasoningEfforts` MUST check the last non-blank update effort,
otherwise the effort-bearing model alias, otherwise the explicit request-level effort.
The check MUST use the exact value before wire normalization. A disallowed effort MUST
return HTTP 403, type `permission_error`, code `reasoning_effort_not_allowed`, and parameter
`reasoning.effort` before quota reservation, account or source selection, or dispatch.

#### Scenario: Exact policy values survive wire normalization

- **WHEN** a Responses, compact Responses, or WebSocket Responses request selects an effort
- **THEN** policy MUST distinguish `xhigh` from `high` and `ultra` from `max` before wire normalization
- **AND** a WebSocket rejection MUST preserve the same code and parameter
- **AND** reapplying policy, including over a signed internal bridge hop, MUST be idempotent and MUST NOT re-authorize the normalized wire value

#### Scenario: Every explicit update is authorized

- **WHEN** the input contains an object of type `configuration_update` with a non-blank string `reasoning.effort`
- **THEN** the proxy MUST trim and case-normalize its effort before authorizing it
- **AND** the proxy MUST authorize every explicit update, even when a later one chooses another effort
- **AND** the last explicit update drives logging and accounting
- **AND** the proxy MUST forward these items verbatim when it authorizes the request
- **AND** an enforced key effort MUST reject any conflicting update with HTTP 403, code `reasoning_effort_not_allowed`, and parameter `reasoning.effort`

#### Scenario: Source-routed aliases follow the active effort policy

- **WHEN** a source-routed Responses request has an active reasoning policy
- **THEN** accepted reasoning aliases MUST align with the authorized canonical effort or be removed
- **AND** blank and disabled aliases MUST NOT mask a later enabled effort
- **AND** provider metadata MUST merge with enabled controls before effort authorization
- **AND** allowed effort-less source controls MUST retain their unrelated fields

#### Scenario: No active reasoning policy

- **WHEN** a source-routed Responses request has no active reasoning policy
- **THEN** source egress MUST retain its provider-shaped reasoning controls and source-specific fields

#### Scenario: Reject max before upstream dispatch

- **GIVEN** an API key with
  `allowedReasoningEfforts: ["minimal", "low", "medium", "high", "xhigh"]`
- **WHEN** a Responses request explicitly supplies `reasoning.effort: "max"`
- **THEN** the proxy returns `403` with code `reasoning_effort_not_allowed`
- **AND** no API-key quota reservation or upstream request is created

#### Scenario: Configuration update effort is authorized as the client-selected value

- **GIVEN** an API key with `allowedReasoningEfforts: ["low", "medium"]`
- **WHEN** a Responses request carries
  `{"type": "configuration_update", "reasoning": {"effort": "medium"}}` as an
  input item and no different request-level effort
- **THEN** the request is authorized and forwarded
- **AND** the item is forwarded verbatim

#### Scenario: Disallowed configuration update effort is rejected before dispatch

- **GIVEN** an API key with `allowedReasoningEfforts: ["low", "medium"]`
- **WHEN** a Responses request carries
  `{"type": "configuration_update", "reasoning": {"effort": "max"}}` as an
  input item
- **THEN** the proxy returns `403` with code `reasoning_effort_not_allowed`
- **AND** no API-key quota reservation or upstream request is created

#### Scenario: Configuration update outranks a model alias

- **GIVEN** an API key with `allowedReasoningEfforts: ["low"]`
- **WHEN** a client sends an effort-bearing model alias that selects `low` and
  also carries
  `{"type": "configuration_update", "reasoning": {"effort": "max"}}`
- **THEN** the proxy rejects the request with code `reasoning_effort_not_allowed`
- **AND** does not forward a request upstream

#### Scenario: Enforced effort conflicts with a configuration update

- **GIVEN** an API key with `enforcedReasoningEffort: "low"`
- **WHEN** a Responses request carries
  `{"type": "configuration_update", "reasoning": {"effort": "high"}}` as an
  input item
- **THEN** the proxy returns `403` with code `reasoning_effort_not_allowed`
- **AND** does not forward a request upstream

An enforced effort cannot be guaranteed while a verbatim item selects a
different one, so the request MUST fail instead of logging the enforced value.

#### Scenario: Alias effort is evaluated as the client-selected value

- **GIVEN** an API key with `allowedReasoningEfforts: ["low", "medium"]`
- **WHEN** a client sends the model alias `gpt-5.6-sol-xhigh`
- **THEN** the proxy rejects the request with code `reasoning_effort_not_allowed`
- **AND** does not forward a request upstream

#### Scenario: Omitted effort remains compatible

- **GIVEN** an API key with `allowedReasoningEfforts: ["low", "medium"]`
- **WHEN** a Responses request omits `reasoning.effort`, uses no effort alias,
  and carries no configuration update item
- **THEN** the proxy does not add or replace a reasoning effort
- **AND** the request continues through the existing route

#### Scenario: Effort-less provider controls remain compatible

- **GIVEN** a source-routed model and an API key with
  `allowedReasoningEfforts: ["low"]`
- **WHEN** a Responses request supplies
  `thinking: {"type": "adaptive", "budget_tokens": 2048}` without an effort
- **THEN** the source receives the original `thinking` object

#### Scenario: Source-routed conflicting alias cannot override policy

- **GIVEN** a source-routed model and an API key with
  `allowedReasoningEfforts: ["low"]`
- **WHEN** a Responses request supplies `reasoning.effort: "low"` and
  `thinking: "max"`
- **THEN** the source receives the canonical `reasoning.effort: "low"`
- **AND** it does not receive the conflicting `thinking` alias

#### Scenario: Blank alias cannot hide a disallowed effort

- **GIVEN** a source-routed model and an API key with
  `allowedReasoningEfforts: ["low"]`
- **WHEN** a Responses request supplies `reasoningEffort: " "` and
  `thinking: "max"`
- **THEN** the service returns `403` with code `reasoning_effort_not_allowed`
- **AND** the source receives no request

#### Scenario: Disabled alias cannot hide an enabled effort

- **GIVEN** a source-routed model and an API key with
  `allowedReasoningEfforts: ["low"]`
- **WHEN** a Responses request supplies `thinking: "disabled"` and
  `enable_thinking: true`
- **THEN** the service evaluates the enabled alias as `medium`
- **AND** returns `403` with code `reasoning_effort_not_allowed`
- **AND** the source receives no request

#### Scenario: Provider metadata cannot hide an enabled effort

- **GIVEN** a source-routed model and an API key with
  `allowedReasoningEfforts: ["low"]`
- **WHEN** a Responses request supplies
  `thinking: {"summary": "auto", "enabled": true}`
- **THEN** the service evaluates the enabled control as `medium`
- **AND** returns `403` with code `reasoning_effort_not_allowed`
- **AND** the source receives no request

#### Scenario: Effort-less provider control survives beside an allowed effort

- **GIVEN** a source-routed model and an API key with
  `allowedReasoningEfforts: ["low"]`
- **WHEN** a Responses request supplies `reasoning.effort: "low"` and
  `thinking: {"type": "adaptive", "budget_tokens": 2048}`
- **THEN** the source receives both the authorized canonical effort and the
  provider control with its unrelated fields intact
