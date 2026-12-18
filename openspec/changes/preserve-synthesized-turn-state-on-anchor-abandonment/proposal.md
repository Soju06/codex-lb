## Why

When repeated zero-event `stream_incomplete` closes trigger `_abandon_durable_http_bridge_continuity`, `rebind_session_account(..., account_id=session.account.id, clear_continuity=True)` unconditionally deletes every row in `http_bridge_session_aliases` for that durable session — including proxy-synthesized `x-codex-turn-state` aliases (`http_turn_*` / `turn_*`). Meanwhile, `find_session_by_latest_turn_state` only checks `ACTIVE` and `DRAINING` rows, ignoring non-detached `CLOSED` rows that still hold `latest_turn_state` and `account_id`. On a multi-account pool, any non-account-neutral client retry (such as a full-history resend with tool outputs) that echoes the proxy-synthesized `x-codex-turn-state` with `previous_response_id=None` then fails `lookup_request_targets` and is rejected forever with `502 previous_response_owner_unavailable`.

## What Changes

- In `DurableBridgeRepository.rebind_session_account` + `_clear_aliases_for_session`, when `clear_continuity=True` and the target `account_id` matches the session's existing non-null `account_id` (same-account poison abandonment), clear `latest_response_id`, `latest_turn_state`, `previous_response_id` aliases, non-`turn_state` aliases, and non-synthesized upstream `turn_state` aliases, while preserving proxy-synthesized `turn_state` aliases (`_is_synthesized_turn_state`). Cross-account rebinds (`existing.account_id != account_id`) continue to delete all aliases.
- In `DurableBridgeRepository.find_session_by_latest_turn_state`, allow non-detached, non-abandoned `CLOSED` rows (`account_id IS NOT NULL` and `continuity_abandoned_at IS NULL`) as the lowest-priority fallback ranked strictly below `ACTIVE` and `DRAINING` (`ACTIVE` -> `DRAINING` -> `CLOSED`).

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `responses-api-compat`: preserve proxy-synthesized `turn_state` aliases across same-account durable anchor abandonment and fall back to non-detached, non-abandoned `CLOSED` rows in `find_session_by_latest_turn_state`.

## Impact

Durable bridge persistence (`app/modules/proxy/durable_bridge_repository.py`), unit/integration tests (`tests/unit/test_durable_bridge_sessions.py`, `tests/integration/test_http_responses_bridge.py`), and OpenSpec. No database schema migrations, configuration changes, or dashboard changes.
