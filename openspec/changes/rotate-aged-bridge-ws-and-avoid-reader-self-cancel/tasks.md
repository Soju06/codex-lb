## Tasks

- [x] Add `connected_at` to `_HTTPBridgeSession` and `replace_connection` in `app/modules/proxy/_service/support.py`
- [x] Record `connected_at` on creation and reconnect in `app/modules/proxy/_service/http_bridge/mixin.py`
- [x] Retire aged idle bridge sessions at 50m in `app/modules/proxy/_service/http_bridge/helpers.py`
- [x] Clear originating `upstream_reader` before spawning deferred retirement tasks in `app/modules/proxy/_service/http_bridge/upstream_events.py`
- [x] Add regression unit tests in `tests/unit/test_proxy_http_bridge.py` and validate all checks
