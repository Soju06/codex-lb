## 1. Implementation

- [x] 1.1 Switch `app/core/clients/proxy_websocket.py` to reuse `_shared_ssl_context()` for `wss://` connections.
- [x] 1.2 Remove redundant `_shared_system_ssl_context()` from `app/core/clients/http.py`.

## 2. Regression coverage

- [x] 2.1 Update `tests/unit/test_http_client.py` to verify `_shared_ssl_context()` includes `certifi` roots when the system store is empty.
- [x] 2.2 Add a real TLS test in `tests/unit/test_proxy_websocket_client.py` confirming `connect_responses_websocket()` succeeds via `certifi` when `SSL_CERT_FILE` / `SSL_CERT_DIR` are empty.

## 3. Validation

- [x] 3.1 Run unit tests, `ruff`, `ty`, and OpenSpec validation.
