## Tasks

- [x] Add `skip_durable_anchor_rehydration_once` to `_HTTPBridgeSession` in `app/modules/proxy/_service/support.py`
- [x] Retire busy pending `codex_session` and create fresh replacement session in `app/modules/proxy/_service/http_bridge/mixin.py`
- [x] Pass `replace_busy_codex_session` via `_call_with_supported_optional_kwargs` and guard against lagging durable rollback in `app/modules/proxy/_service/http_bridge/streaming.py`
- [x] Add unit and integration tests in `tests/unit/test_proxy_http_bridge.py` and `tests/integration/test_http_responses_bridge.py`
- [x] Validate OpenSpec, ruff, ty, targeted pytest suites, and sequential stack `git merge-tree`
