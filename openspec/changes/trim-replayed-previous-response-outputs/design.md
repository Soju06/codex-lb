## Context

Proxy-injected `previous_response_id` anchors rely on `last_completed_input_count` + prefix fingerprinting to strip the previous turn's input items. Because `last_completed_input_count` excludes upstream-generated output items from the completed response, a full-history resend echoes those outputs immediately after `input[:stored_count]`.

## Decisions

- **Ordered signature matching with fail-closed identity rules**: Each completed output item in `{"reasoning", "message"(role="assistant"), "function_call", "custom_tool_call", "apply_patch_call", "tool_search_call", "web_search_call"}` records `(item_type, item_id, call_id, content_fingerprint)`. Input items match in order (allowing omitted items like `reasoning` or `web_search_call` to be skipped) by `id`, `call_id`, or normalized `content_fingerprint` (using `_normalize_assistant_content` so `output_text` `annotations: []` aligns with client payloads) only when neither `id` nor `call_id` is present. Conflicting explicit identifiers fail closed.
- **No heuristic fallback on full-resend suffixes**: Session-anchored HTTP bridge and WebSocket suffixes trim ONLY items proven against `last_completed_output_items` for the matching `last_completed_response_id`, never falling back to `_trim_*_previous_response_input_items` (which could strip unproven `id`-bearing tool calls on a full-resend suffix or after durable reattach).
- **Boundary and pair guards**: Trimming never reduces `input` to `[]` and refuses to split an incomplete, mismatched, or server-owned `tool_search` pair.
