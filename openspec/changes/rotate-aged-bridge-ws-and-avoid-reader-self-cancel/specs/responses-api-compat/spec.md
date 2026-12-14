## ADDED Requirements

### Requirement: Aged idle HTTP bridge WebSockets rotate proactively and reader-failure retirement avoids self-cancellation

Idle HTTP bridge sessions whose upstream WebSocket `connected_at` age reaches 50 minutes MUST be evicted cleanly during registry pruning even if `last_used_at` is fresh, while busy or synthetic (`connected_at=None`) sessions remain untouched. Deferred retirement child tasks spawned by an exiting `upstream_reader` MUST NOT attempt to cancel and await that originating reader task.

#### Scenario: Idle session past 50-minute connection age is rotated while busy and fresh sessions stay open

- **WHEN** `_prune_http_bridge_sessions_locked` inspects sessions whose `connected_at` is >= 3000s old despite a recent `last_used_at`
- **THEN** idle sessions without waiters/handoff/pending requests are evicted with `reason=websocket_max_connection_age`, while younger sessions, `connected_at=None` sessions, and busy sessions stay registered

#### Scenario: Reader-failure retirement from inside `upstream_reader` does not self-cancel

- **WHEN** `_fail_http_bridge_reader_and_maybe_retire` runs inside `session.upstream_reader` and spawns deferred retirement
- **THEN** it clears `session.upstream_reader` before running retirement so closing the session finishes immediately without `Timed out waiting for http bridge upstream reader cancellation`
