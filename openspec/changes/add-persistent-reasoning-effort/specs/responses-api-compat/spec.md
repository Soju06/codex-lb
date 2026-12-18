## ADDED Requirements

### Requirement: Persistent reasoning effort maps to disabled on the upstream wire

Outbound upstream Responses payloads whose `reasoning.effort` or
`configuration_update` item effort resolves to `persistent` MUST forward
`"disabled"` on an outbound copy, while preserving `"disabled"` verbatim,
leaving `none` unchanged, and keeping stored client settings unchanged.

#### Scenario: Client-requested persistent forwards as disabled

- **WHEN** a client sends a Responses request with `reasoning: {"effort": "persistent"}`
- **THEN** the forwarded upstream payload uses `reasoning.effort: "disabled"`

#### Scenario: Wire disabled forwards verbatim

- **WHEN** a client sends a Responses request with `reasoning: {"effort": "disabled"}`
- **THEN** the forwarded upstream payload keeps `reasoning.effort: "disabled"`

#### Scenario: Enforced persistent forwards as disabled

- **GIVEN** an API key configured with `enforcedReasoningEffort: "persistent"`
- **WHEN** a request is proxied with that API key
- **THEN** the forwarded upstream payload uses `reasoning.effort: "disabled"`
- **AND** a `configuration_update` item with `effort: "persistent"` is normalized to `"disabled"` on the outbound payload copy while stored client settings remain `"persistent"`
- **AND** a `configuration_update` item with `effort: "disabled"` is accepted without conflict and preserved verbatim

#### Scenario: Configuration update persistent forwards as disabled

- **GIVEN** an unrestricted request or an API key allowing `persistent`
- **WHEN** a client sends a `configuration_update` input item with `reasoning: {"effort": "persistent"}`
- **THEN** the outbound payload copy carries `reasoning.effort: "disabled"` inside that `configuration_update` item (and at request level when request-level `reasoning.effort` is `persistent`)
- **AND** adjacent `configuration_update` items already set to `"disabled"` are preserved verbatim without mutating caller input objects

## MODIFIED Requirements

### Requirement: API-key reasoning allowlists reject disallowed explicit efforts

When an authenticated API key has a non-null
`allowedReasoningEfforts` policy, the proxy MUST derive the client-selected
effort from an explicit `reasoning.effort`, a non-blank `configuration_update`
effort, a supported model alias, or an enabled provider reasoning alias before
performing wire-level normalization. Policy values remain exact client-plane
choices: `xhigh` does not authorize `high`, `ultra` does not authorize `max`,
and `persistent` does not authorize `none`, even where downstream wire forms
coincide. Because Codex CLI transmits `persistent` on the wire as `disabled`,
wire `disabled` MUST map to client-plane `persistent` during policy evaluation:
it MUST be allowed when `persistent` is in `allowedReasoningEfforts` and MUST be
rejected when `persistent` is absent. If the client-selected effort is not in
the policy, the proxy MUST reject the request before quota reservation, account
or source selection, or upstream dispatch. The rejection MUST use HTTP 403,
OpenAI error type `permission_error`, code `reasoning_effort_not_allowed`, and
parameter `reasoning.effort`.

The policy MUST apply to Responses, compact Responses, and WebSocket Responses
requests. Its WebSocket error event MUST preserve the same error code and
parameter. It MUST evaluate the client-plane effort before existing
unsupported-effort fallback and `ultra` -> `max` / `persistent` -> `disabled`
upstream-wire aliasing. A request that omits an effort MUST retain current
default behavior. Applying the policy more than once to the same request,
including across a signed internal HTTP bridge hop, MUST be idempotent and MUST
NOT re-authorize an already-normalized wire value as though it were the original
client choice. Before source-routed Responses traffic is forwarded, accepted
reasoning aliases MUST be aligned with the authorized canonical
`reasoning.effort` or removed so a conflicting alias cannot select a disallowed
effort upstream. Blank alias strings MUST be treated as absent and MUST NOT mask
a later effort-bearing alias during authorization. Disabled aliases MUST
likewise be treated as inactive rather than masking a separate enabled reasoning
alias. Provider reasoning metadata MUST be merged with enabled controls before
effort authorization instead of masking their implicit `medium` effort. When no
reasoning policy is active, source egress MUST retain existing provider-shaped
reasoning controls and their source-specific fields. An allowlist MUST also
preserve provider-shaped controls that select no effort; their unrelated fields
do not participate in effort authorization.

#### Scenario: Reject max before upstream dispatch

- **GIVEN** an API key with
  `allowedReasoningEfforts: ["minimal", "low", "medium", "high", "xhigh"]`
- **WHEN** a Responses request explicitly supplies `reasoning.effort: "max"`
- **THEN** the proxy returns `403` with code `reasoning_effort_not_allowed`
- **AND** no API-key quota reservation or upstream request is created

#### Scenario: Wire disabled is authorized when persistent is allowed

- **GIVEN** an API key with `allowedReasoningEfforts: ["low", "persistent"]`
- **WHEN** a Responses request or `configuration_update` supplies `effort: "disabled"`
- **THEN** the proxy authorizes the request and forwards `disabled` upstream
- **AND** a request with `reasoning.effort: "none"` is still rejected with `reasoning_effort_not_allowed`

#### Scenario: Wire disabled and persistent are rejected when persistent is disallowed

- **GIVEN** an API key with `allowedReasoningEfforts: ["low", "medium"]`
- **WHEN** a Responses request supplies `reasoning.effort: "disabled"` or `"persistent"`
- **THEN** the proxy rejects the request with HTTP 403 and code `reasoning_effort_not_allowed`

#### Scenario: Alias effort is evaluated as the client-selected value

- **GIVEN** an API key with `allowedReasoningEfforts: ["low", "medium"]`
- **WHEN** a client sends the model alias `gpt-5.6-sol-xhigh`
- **THEN** the proxy rejects the request with code `reasoning_effort_not_allowed`
- **AND** does not forward a request upstream

#### Scenario: Omitted effort remains compatible

- **GIVEN** an API key with `allowedReasoningEfforts: ["low", "medium"]`
- **WHEN** a Responses request omits `reasoning.effort` and uses no effort alias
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
  original `thinking` object
