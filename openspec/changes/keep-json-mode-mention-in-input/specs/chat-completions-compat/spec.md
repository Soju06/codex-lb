## MODIFIED Requirements

### Requirement: Map chat requests to Responses wire format

The service MUST map system and developer messages to `instructions` and other messages to Responses `input`. In `json_object` mode, instruction messages whose text contains the case-insensitive substring `json` MUST instead stay in `input` in order as `developer` messages. The service MUST normalize tool definitions, map `tool_choice`, `reasoning_effort`, and `response_format` consistently, and MUST NOT silently ignore unsupported fields that change behavior.

#### Scenario: System message normalization
- **WHEN** the client sends a `system` message followed by a `user` message
- **AND** the request does not use `response_format.type = "json_object"`
- **THEN** the service maps the system content to `instructions` and the user message to `input`

#### Scenario: JSON object response format preserves instruction-role messages
- **WHEN** the client sends `response_format: {"type":"json_object"}` with a `system` or `developer` message that instructs JSON output
- **THEN** the mapped Responses payload keeps that message in `input` with the `developer` role
- **AND** the mapped `instructions` value does not contain that message content
- **AND** the retained message stays in its original position among the forwarded input messages

#### Scenario: JSON object response format with an instruction that does not mention JSON
- **WHEN** the client sends `response_format: {"type":"json_object"}` and a `system` message that does not mention JSON
- **THEN** the service maps that system content to `instructions`

#### Scenario: Tool choice values
- **WHEN** the client sets `tool_choice` to `none`, `auto`, or `required`
- **THEN** the service forwards the value consistently in the mapped Responses request
