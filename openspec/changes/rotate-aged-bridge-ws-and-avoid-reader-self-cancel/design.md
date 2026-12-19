## Design

### Proactive Connection-Age Rotation for HTTP Bridge WebSockets

1. Add optional `connected_at: float | None = None` to `_HTTPBridgeSession` and accept `connected_at: float | None = None` in `replace_connection(...)`. Leaving the default `None` ensures unit tests constructing synthetic `_HTTPBridgeSession` objects without an explicit timestamp are unaffected.
2. In `_create_http_bridge_session`, initialize `connected_at` alongside `last_used_at` from `clock_for(self).monotonic()`. In `_reconnect_http_bridge_session`, refresh `connected_at=clock_for(self).monotonic()` when installing the replacement WebSocket via `replace_connection(...)`.
3. Define `_HTTP_BRIDGE_MAX_CONNECTION_AGE_SECONDS = 50.0 * 60.0` in `app/modules/proxy/_service/http_bridge/helpers.py`. In `_prune_http_bridge_sessions_locked`, after existing admission-waiter, handoff, reservation, and `pending_count` safety guards, treat `session.connected_at is not None and now - session.connected_at >= _HTTP_BRIDGE_MAX_CONNECTION_AGE_SECONDS` as eligible for idle eviction even if `last_used_at` is recent, logging `evict_idle` with `detail="reason=websocket_max_connection_age"`.

### Avoiding Reader Self-Cancellation Deadlock During Deferred Retirement

In `_fail_http_bridge_reader_and_maybe_retire`:
1. Capture `originating_reader = asyncio.current_task()` at entry to the `finally:` block.
2. Before invoking `_retire_stale_pending_http_bridge_session` inside `_reader_strike_and_clear()` and before spawning `waiterless_retirement_task`, clear `session.upstream_reader = None` if `session.upstream_reader is originating_reader`.
3. Because the originating reader task is already winding down and awaiting that child task via `_await_task_deferring_cancellation`, clearing `session.upstream_reader` prevents `_close_http_bridge_session_resources` from attempting to cancel and wait for its own blocked parent task.
