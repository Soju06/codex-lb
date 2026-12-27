## ADDED Requirements

### Requirement: Explicit continuations preserve client visualization state

When trimming replay before the first tool output on an explicit `previous_response_id` follow-up, the WebSocket and HTTP bridge paths MUST retain the adjacent `untrusted_input` function call if that output is a `function_call_output` with the same `visualization_state_`-prefixed `call_id`.

#### Scenario: A new visualization follows replayed items

- **WHEN** an otherwise trimmable prefix ends with a matching visualization call immediately before its output
- **THEN** the proxy trims the earlier replay and forwards the call, output, and remaining input in order with the same `previous_response_id`

#### Scenario: An ordinary call or mismatched output does not qualify

- **WHEN** the call name, ID prefix, output type, or ID match is absent
- **THEN** the proxy applies the existing replay rules without extending the retained input
