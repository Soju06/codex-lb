## Why

Modern Codex CLI requests with `reasoning.context == "all_turns"` carry benign
client-local bookkeeping that caused `codex-lb`'s account-neutral replay safety
and durable full-resend checks to classify every full-history resend as
`account_scoped_input`. When the session's owning account became rate-limited,
healthy accounts were eligible, yet the proxy refused to retire the owner or
fail over and returned `502 previous_response_owner_unavailable` /
`503 continuity_owner_policy_conflict` in a reconnect loop.

## What Changes

- Recognize Codex-local `reasoning.context == "all_turns"` wire shapes in
  `app/modules/proxy/replay_safety.py`:
  - `client_metadata.parent_turn_id`
  - `configuration_update` input items carrying an account-neutral `reasoning` object
  - `output_text` parts with empty `annotations: []` and empty or null `logprobs`
  - list-shaped tool outputs containing empty `input_text`/`text` string parts
  - `content_item_metadata` entries inside `internal_chat_message_metadata_passthrough`
    whose only key is a non-empty `provenance` map of non-blank strings or booleans
- Add opt-in `codex_context_all_turns` handling (threaded from
  `app/modules/proxy/_service/http_bridge/streaming.py` via
  `is_codex_all_turns_context_payload(payload)`) so non-`all_turns` callers keep
  their existing strict checks unchanged while `all_turns` full-history resends:
  - accept Codex-local `at_<uuid>` on canonical `additional_tools` bundles,
    `msg_<uuid>` on transparent Codex developer messages outside pending tool
    batches, and `fco_<uuid>` / `ctco_<uuid>` on prefix-settling tool outputs
  - tolerate transparent Codex developer messages and `configuration_update`
    items between settled turns and trailing after settled tool outputs (never
    inside pending tool batches)
  - validate and strip Codex-local `internal_chat_message_metadata_passthrough`
    and `namespace` fields during the suffix self-contained check
- Preserve fail-closed rejection for genuinely account-scoped items (such as
  `agent_message` with `encrypted_content`), non-empty `annotations` or
  `logprobs`, empty text inside non-tool-output messages, and foreign/server-shaped
  item IDs.

## Impact

- Affected spec: `sticky-session-operations`
- Affected code: `app/modules/proxy/replay_safety.py`,
  `app/modules/proxy/_service/http_bridge/streaming.py`
