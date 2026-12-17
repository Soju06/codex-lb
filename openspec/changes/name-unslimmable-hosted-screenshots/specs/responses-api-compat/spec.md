## ADDED Requirements

### Requirement: Size errors name hosted computer screenshots that cannot be slimmed

When a `response.create` size rejection or a compact fail-closed size error involves input that holds hosted computer screenshots (`computer_call_output` items with an inline `data:image/` `computer_screenshot` output), the error message MUST name that item type and count and MUST tell the caller to remove them or start a new thread. Error codes, types, params and status codes MUST NOT change.

#### Scenario: Oversized response.create holds a hosted screenshot
- **WHEN** a websocket or HTTP `/v1/responses` or `/backend-api/codex/responses` request still exceeds the upstream websocket budget after historical slimming
- **AND** its `input` holds a hosted computer screenshot with an inline `data:image/` URL
- **THEN** the service rejects it with status `400` and error code `payload_too_large`
- **AND** the error message names `computer_call_output` with a `computer_screenshot` output and the number of such items
- **AND** it tells the caller to remove the screenshot or start a new thread

#### Scenario: Compact fails closed on a required hosted screenshot
- **WHEN** compact input cannot be trimmed to the upstream budget and its required items include a hosted computer screenshot with an inline `data:image/` URL
- **THEN** the service returns `responses_compact_input_too_large` with `param = input`
- **AND** the error message names `computer_call_output` with a `computer_screenshot` output and says compaction cannot slim it
- **AND** it tells the caller to remove the screenshot or start a new thread

#### Scenario: Size errors without hosted screenshots keep their messages
- **WHEN** either size error happens and the input holds no hosted computer screenshot with inline image bytes
- **THEN** the error message is unchanged
