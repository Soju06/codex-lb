## ADDED Requirements

### Requirement: Account-neutral replay accepts benign Codex all_turns wire shapes

For Responses requests with `reasoning.context == "all_turns"`, replay-safety
classification and HTTP bridge durable full-resend context retention MUST accept
Codex-local bookkeeping that carries no account-scoped upstream state, while
continuing to reject genuinely account-scoped items and non-`all_turns`
unproven developer positions.

#### Scenario: Codex all_turns full resend fails over from a rate-limited owner

- **GIVEN** a bridged HTTP Responses session whose owner account is rate limited
  beyond the request deadline and another eligible account is active
- **AND** the client sends an unanchored full-history resend with
  `reasoning.context == "all_turns"`, `client_metadata.parent_turn_id`,
  `configuration_update`, `additional_tools` with an `at_<uuid>` ID,
  transparent Codex developer messages with `msg_<uuid>` IDs and
  `content_item_metadata`, assistant `output_text` parts with empty
  `annotations: []` and `logprobs: []`, and list-shaped tool outputs containing
  empty `input_text` strings
- **WHEN** the proxy evaluates replay eligibility
- **THEN** the resend is classified as account-neutral and context-preserving
- **AND** the proxy retires the unavailable owner and serves the turn on the
  healthy account

#### Scenario: Account-scoped items and non-empty metadata remain fail-closed

- **GIVEN** a Codex `reasoning.context == "all_turns"` request containing an
  `agent_message` with `encrypted_content`, non-empty `annotations` or
  `logprobs`, an empty `input_text` in a user message, invalid
  `content_item_metadata`, or a server-shaped ID on a developer message or
  prefix-settling tool output
- **WHEN** the proxy evaluates replay eligibility
- **THEN** the request is rejected as non-account-neutral and MUST NOT move to
  another account

#### Scenario: Non-all_turns requests retain strict developer-position checks

- **GIVEN** a request without `reasoning.context == "all_turns"` that carries a
  trailing developer message after a tool output
- **WHEN** the proxy evaluates context retention
- **THEN** the request remains rejected under the existing strict check
