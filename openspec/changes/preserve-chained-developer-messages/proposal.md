# Why

Responses and compact request normalization hoisted both `system` and `developer`
input messages into top-level `instructions` whenever `input` did not contain an
`additional_tools` item (`_normalize_responses_input_instructions_with_positions`).

In the upstream Responses API, `previous_response_id` carries forward a response's
`input` items, not its top-level `instructions`. When `codex-lb` hoists a `developer`
message into `instructions` on a prewarm (`generate: false`) or on an incremental
first turn chained to a prewarm (which carries `developer` messages such as
`AGENTS.md`, skills, permissions, and hooks without repeating `additional_tools`),
every subsequent chained request (such as tool-output turns) loses those `developer`
messages silently and breaks prompt-cache prefix reuse.

Upstream accepts `role: "developer"` directly in `input`, while rejecting
`role: "system"` in `input`.

# What Changes

- Stop hoisting `developer`-role input messages into top-level `instructions`;
  keep `developer` messages in `input` in their original position while still
  applying standard message input sanitization and defaulting missing/null
  `instructions` to `""`.
- Continue hoisting `system`-role instruction messages (`type` omitted or
  `"message"`) into `instructions` (except when `text.format.type` is
  `json_object` and the message mentions JSON, which remains kept in `input` as
  `role: "developer"`).
- Keep Responses Lite (`additional_tools`) and non-message directive preservation
  rules unchanged.

# Capabilities

### Modified Capabilities

- `responses-api-compat`: Responses and compact normalization keep `developer`
  input messages in `input` in their original position while continuing to hoist
  `system` instruction messages and preserve non-message directives.

# Impact

- Code: `app/core/openai/requests.py`
- Tests: `tests/unit/test_openai_requests.py`,
  `tests/unit/test_chat_request_mapping.py`,
  `tests/unit/test_http_bridge_forwarding.py`,
  `tests/unit/test_replay_safety.py`,
  `tests/fixtures/passthrough_request_corpus.json`,
  `tests/integration/test_proxy_responses.py`,
  `tests/integration/test_http_responses_bridge.py`,
  `tests/integration/test_proxy_websocket_responses.py`
