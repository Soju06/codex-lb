## Context

Proxy-synthesized `x-codex-turn-state` markers (`http_turn_*` / `turn_*`) are minted by `codex-lb` to track HTTP-bridge affinity and continuity ownership on the originating account — unlike opaque upstream turn-state tokens, they do not depend on a poisoned upstream `previous_response_id` anchor.

## Decisions

- **Preserve only synthesized `turn_state` aliases on same-account continuity clear**: Inside `rebind_session_account(..., clear_continuity=True)`, reading `HttpBridgeSessionRecord.account_id` under the existing fenced `sqlite_writer_section` lets `_clear_aliases_for_session` distinguish same-account abandonment (`existing_account_id == account_id`) from cross-account rebind without changing the method signature. Same-account abandonment still clears all response anchors (`latest_response_id`, `latest_turn_state`, `latest_input_*`, `latest_pending_tool_calls_json`), all non-`turn_state` aliases (`previous_response_id`, `session_header`), and all upstream non-synthesized `turn_state` aliases, while preserving proxy-synthesized `turn_state` aliases (`_is_synthesized_turn_state(alias_value)`).
- **Allow non-detached, non-abandoned `CLOSED` rows as lowest-priority `latest_turn_state` fallback**: Aligns `find_session_by_latest_turn_state` with `resolve_alias` + `durable_bridge_snapshot_is_detached` so a `CLOSED` row that still names an `account_id` and has `continuity_abandoned_at IS NULL` remains resolvable behind `ACTIVE` and `DRAINING` rows.
