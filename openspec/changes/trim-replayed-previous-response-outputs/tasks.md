## 1. Implementation

- [x] 1.1 Add `_CompletedOutputItemSignature`, request/session/continuity output tracking, and `_trim_replayed_completed_output_prefix` in `support.py`.
- [x] 1.2 Capture qualifying outputs on `response.output_item.done` (with `response.completed` fallback), clear on `response.created` and replay staging, and clear/sync persisted signatures across retire, denial, failover, and durable reattach.
- [x] 1.3 Wire exclusive known-outputs prefix trimming vs unknown-anchor legacy fallback into HTTP bridge (`store_context_input_trimmed`, `owner_forward_recovery_anchor_injected`) and WebSocket (`session_anchor`) before interrupted tool-output injection.
- [x] 1.4 Add unit and integration tests covering tool turns, non-tool turns, durable fallback, interrupted turns, empty-result guard, unmatched synthetic messages, `tool_search` pair guards, and trailing new `id`-bearing call preservation.
