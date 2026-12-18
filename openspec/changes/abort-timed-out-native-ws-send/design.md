## Design

### Payload-Scaled Native WebSocket Send Timeout

1. Add `_NATIVE_WEBSOCKET_MAX_SEND_TIMEOUT_SECONDS = 180.0`, `_NATIVE_WEBSOCKET_SEND_SIZE_FLOOR_BYTES = 64 * 1024`, and `_NATIVE_WEBSOCKET_SEND_MIN_BYTES_PER_SECOND = 128 * 1024` in `app/core/clients/native_egress.py` (no new `CODEX_LB_*` settings).
2. Add `_websocket_send_timeout_seconds(payload_bytes)`: frames up to 64 KiB keep `_NATIVE_WEBSOCKET_COMMAND_TIMEOUT_SECONDS` (30s); larger frames add `(payload_bytes - 64 KiB) / 128 KiB/s`, capped at `max(base, 180.0)` so multi-megabyte image payloads survive degraded uplinks without disabling bounds.
3. Pass the computed timeout from `NativeEgressWebSocket.send_text` (UTF-8 byte length) and `send_bytes` (`len(data)`) into `NativeEgressWebSocket._send`.

### Immediate Helper Abort on Send Timeout & Bounded Close

1. Track `_cancel_in_progress` and `_send_unacknowledged` on `NativeEgressWebSocket`.
2. Add `NativeEgressWebSocket._abort_transport(terminal_failure=None)` using `_await_cleanup_deferring_cancellation`: fail pending command futures, record `terminal_failure` if unset, cancel and await `_pump_task` while `_cancel_in_progress=True` (so `_pump`'s `finally:` leaves `self._client._streams` registered), call `self._client._cancel_request(...)` so `{"type": "cancel"}` reaches `codex-lb-native-egress` and aborts the blocked Rust WebSocket task, and finally clear `_cancel_in_progress` and call `self._finish()`.
3. On `TimeoutError` inside `_send` when `not allow_closing`: pop `command_id` from `self._pending` first, mark `self._send_unacknowledged = True`, call `await self._abort_transport(error)`, and raise `NativeEgressTransportError(..., failure_phase="websocket_send")`. On `asyncio.CancelledError` after command dispatch (`dispatched=True`) when `not allow_closing` and `not future.done()`, mark `self._send_unacknowledged = True`.
4. In `NativeEgressWebSocket.close`: if `self._send_unacknowledged`, call `await self._abort_transport()` immediately without queuing `websocket_close`; otherwise pass `timeout_seconds=_NATIVE_CANCEL_TIMEOUT_SECONDS` to `_send("websocket_close", allow_closing=True, ...)` and call `await self._abort_transport()` on failure (except when `self._remote_closed` is already true).
