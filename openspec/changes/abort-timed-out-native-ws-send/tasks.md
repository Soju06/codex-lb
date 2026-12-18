## Tasks

- [x] Add payload-scaled WebSocket send timeout helper `_websocket_send_timeout_seconds` in `app/core/clients/native_egress.py`
- [x] Add `_abort_transport`, send-timeout abort, cancelled-send fast abort on close, and bounded `close()` wait in `app/core/clients/native_egress.py`
- [x] Preserve `self._client._streams` registration during `_abort_transport` pump cancellation so `_cancel_request` sends `cancel` to the helper
- [x] Add unit regression tests in `tests/unit/test_native_egress.py` and run checks and `openspec validate --specs`
