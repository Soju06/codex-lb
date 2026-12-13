## Context

Proxy-injected `previous_response_id` anchors rely on `last_completed_input_count` + prefix fingerprinting to strip the previous turn's input items. Because `last_completed_input_count` excludes upstream-generated output items from the completed response, a full-history resend echoes those outputs immediately after `input[:stored_count]`.

## Decisions

- **Ordered signature matching with fail-closed identity rules**: Each completed output item in `{"reasoning", "message"(role="assistant"), "function_call", "custom_tool_call", "apply_patch_call", "tool_search_call", "web_search_call"}` records `(item_type, item_id, call_id, content_fingerprint)`. Input items match in order (allowing omitted items like `reasoning` or `web_search_call` to be skipped) by `id`, `call_id`, or `content_fingerprint` only when neither `id` nor `call_id` is present. Conflicting explicit identifiers fail closed.
- **Exclusive known-outputs vs unknown-anchor fallback**: When `last_completed_output_items_known` holds for the active `last_completed_response_id`, only `_trim_replayed_completed_output_prefix` runs so an unmatched trailing `id`-bearing tool call is never misclassified as an upstream output. Only when recorded outputs are absent/unknown (such as durable reattach onto a fresh in-memory session) does the existing `_trim_*_previous_response_input_items` heuristic run.
- **Boundary and pair guards**: Trimming never reduces `input` to `[]` and refuses to split an incomplete, mismatched, or server-owned `tool_search` pair.
