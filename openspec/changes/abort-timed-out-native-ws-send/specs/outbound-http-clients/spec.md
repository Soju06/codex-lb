## ADDED Requirements

### Requirement: Native WebSocket send timeouts scale with payload size and abort stuck helper tasks

`NativeEgressWebSocket` MUST scale WebSocket send timeouts from `_NATIVE_WEBSOCKET_COMMAND_TIMEOUT_SECONDS` (up to 64 KiB) to 180 seconds at 128 KiB/s. Timed-out sends MUST abort the helper stream via `cancel` and unregister it while keeping sibling helper streams intact. Cancelled unacknowledged sends MUST abort on `close()` without `websocket_close`, and `close()` MUST use `_NATIVE_CANCEL_TIMEOUT_SECONDS` and retain stream registration until `cancel` runs.

#### Scenario: Send timeout scales with payload size and caps at 180 seconds

- **WHEN** `_websocket_send_timeout_seconds` is evaluated for small, multi-megabyte, and oversized frames
- **THEN** frames up to 64 KiB receive `_NATIVE_WEBSOCKET_COMMAND_TIMEOUT_SECONDS`
- **AND** multi-megabyte frames scale linearly at 128 KiB/s above 64 KiB up to 180 seconds

#### Scenario: Send acknowledgement timeout aborts the helper task and leaves close fast

- **WHEN** `websocket_send_text` times out waiting for `websocket_sent`
- **THEN** Python raises `NativeEgressTransportError` with `failure_phase="websocket_send"`
- **AND** Python sends `cancel` to the native helper, unregisters the stream, completes a subsequent `close()` without sending `websocket_close`, and keeps sibling helper connections working

#### Scenario: Cancelled mid-flight send aborts on close without waiting for close acknowledgement

- **WHEN** a `send_text` call is cancelled after dispatching `websocket_send_text` and before receiving `websocket_sent`
- **THEN** a subsequent `close()` skips `websocket_close`, sends `cancel` to the helper, and unregisters the stream

#### Scenario: Close bounds its wait to cancel timeout and delivers cancel on failure

- **WHEN** `close()` times out waiting for `websocket_close` acknowledgement after `_NATIVE_CANCEL_TIMEOUT_SECONDS`
- **THEN** `close()` does not wait for `_NATIVE_WEBSOCKET_COMMAND_TIMEOUT_SECONDS`
- **AND** Python delivers `cancel` to the helper and unregisters the stream
