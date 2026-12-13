## Why

When HTTP bridge `store_context_input_trimmed` or direct WebSocket `session_anchor` continuity injects `previous_response_id` on a full-history follow-up turn, it trims only `last_completed_input_count` (the previous turn's input items). Completed output items emitted by that anchored response (`reasoning`, assistant `message`, `function_call`, `custom_tool_call`, `apply_patch_call`, `tool_search_call`, `web_search_call`) remain at the head of the trimmed suffix, so upstream receives them both through `previous_response_id` and in `input`, duplicating actions and output tokens.

## What Changes

- Record ordered completed output item signatures (`item_type`, `item_id`, `call_id`, and normalized `(item_type, role, content)` fingerprint) per request on `response.output_item.done` (with `response.completed` `response.output` fallback), clearing on `response.created` and replay staging, and persist them on `_HTTPBridgeSession` and `_WebSocketContinuityState` alongside `last_completed_response_id`.
- Normalize assistant message `content` via `_normalize_assistant_content` when computing `content_fingerprint` so empty `"annotations": []` on upstream `output_text` parts matches normalized client replays.
- Clear persisted completed output signatures whenever `last_completed_response_id` is cleared, retired, denied, reset on failover/rebind, or replaced by a different durable `latest_response_id`.
- When trimming a session-anchored HTTP bridge or direct WebSocket follow-up suffix and recorded `last_completed_output_items` exist for that anchor, strip only the matching replayed completed-output prefix in order (skipping omitted `reasoning`/`web_search_call` items); never run the blind marker-based heuristic trimmer on full-resend suffixes, so unproven trailing `id`-bearing items and suffixes after durable reattach are preserved fail-closed.
- Preserve full-history fingerprints, item counts, and unanchored fresh-replay payloads untouched.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `responses-api-compat`: trim replayed completed output prefixes on session-anchored HTTP bridge and WebSocket follow-up turns without dropping new client-supplied calls or synthetic context.

## Impact

HTTP bridge session continuity (`streaming.py`, `upstream_events.py`, `mixin.py`, `accepted_replay.py`), direct WebSocket continuity (`websocket/mixin.py`, `websocket/helpers.py`), shared continuity support helpers (`support.py`, `service.py`), unit/integration tests, and OpenSpec. No settings, database schema, or dashboard changes.
