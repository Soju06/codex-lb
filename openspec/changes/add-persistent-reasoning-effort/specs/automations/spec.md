## ADDED Requirements

### Requirement: Automations accept persistent reasoning effort and dispatch disabled on the wire

Automation job create and update APIs and dashboard dialogs SHALL accept
`persistent` as a valid `reasoningEffort` when supported by the selected model.
When dispatching an automation compact ping upstream, the service MUST alias
`persistent` to `disabled` on the wire and in `request_logs.reasoning_effort`,
while retaining `persistent` in the persisted automation job configuration and
automation run history.

#### Scenario: Automation compact ping with persistent dispatches disabled

- **GIVEN** an automation configured with a model advertising `persistent` and `reasoningEffort: "persistent"`
- **WHEN** an automation run dispatches its compact ping upstream
- **THEN** the dispatched compact payload uses `reasoning.effort: "disabled"`
- **AND** the stored job configuration and automation run history keep `reasoningEffort: "persistent"`
