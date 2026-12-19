## ADDED Requirements

### Requirement: Aged idle HTTP bridge WebSockets rotate proactively and reader-failure retirement avoids self-cancellation

Idle HTTP bridge sessions aged >= 50 minutes MUST rotate during pruning unless pending work, terminal settlement, waiters, or handoff keep them busy. Request-path pruning at `max_sessions` MUST await closing detached rotated sessions before capacity checks. Deferred retirement tasks MUST stay tracked in `_background_cleanup_tasks` for shutdown draining and clear `session.upstream_reader`.

#### Scenario: Idle session past 50-minute connection age is rotated while busy and fresh sessions stay open

- **WHEN** `_prune_http_bridge_sessions_locked` inspects sessions whose `connected_at` is >= 3000s old despite a recent `last_used_at`
- **THEN** idle sessions without waiters/handoff/pending requests/active terminal settlement are evicted with `reason=websocket_max_connection_age`, while younger sessions within idle TTL, `connected_at=None` sessions within idle TTL, and busy/settling sessions stay registered

#### Scenario: Request-path age rotation closes detached sockets before checking replacement capacity

- **WHEN** request admission at `max_sessions` prunes an aged idle session from `_http_bridge_sessions`
- **THEN** replacement admission closes the detached aged session before enforcing `max_sessions` (falling back to `capacity_exhausted_active_sessions` only if bounded close times out)

#### Scenario: Reader-failure retirement from inside `upstream_reader` does not self-cancel and stays shutdown-tracked

- **WHEN** `_fail_http_bridge_reader_and_maybe_retire` runs inside `session.upstream_reader` and spawns deferred retirement
- **THEN** it registers the deferred retirement task in `_background_cleanup_tasks` and clears `session.upstream_reader` before running retirement so closing the session finishes immediately while `close_all_http_bridge_sessions` still drains the deferred retirement task
