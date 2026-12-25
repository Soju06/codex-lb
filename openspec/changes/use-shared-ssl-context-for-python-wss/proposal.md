## Why

On Windows, Python's bare `ssl.create_default_context()` only sees the expired cross-signed `ISRG Root X2` (`notAfter: Sep 15 16:00:00 2025 GMT`), whereas `certifi` ships the self-signed `ISRG Root X2` valid until `2040-09-17`. After `chatgpt.com` rotated its TLS certificate on `2026-12-23` to Let's Encrypt's `YE1` intermediate chaining to `ISRG Root X2`, aiohttp clients continued working (because `_shared_ssl_context()` loads `certifi.where()` on top of system trust), while the Python `websockets` fallback failed every handshake with `502 Bad Gateway` (`[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate has expired`) because it used a separate `_shared_system_ssl_context()` without `certifi`.

## What Changes

- Reuse `_shared_ssl_context()` (`ssl.create_default_context()` + `certifi.where()`) for Python `wss://` connections in `app/core/clients/proxy_websocket.py`, matching all outbound aiohttp clients.
- Remove the redundant `_shared_system_ssl_context()` helper from `app/core/clients/http.py` so one shared verification context is warmed during `init_http_client()` and cleared during `close_http_client()`.
- Add unit/TLS regression coverage verifying Python `wss://` connections verify chains rooted in `certifi` even when the system trust store (`SSL_CERT_FILE` / `SSL_CERT_DIR`) is empty.

## Capabilities

### Modified Capabilities

- `outbound-http-clients`: align Python `wss://` server verification with the shared system + `certifi` verification context used by aiohttp connectors.

## Impact

- Code: `app/core/clients/http.py`, `app/core/clients/proxy_websocket.py`.
- Tests: `tests/unit/test_http_client.py`, `tests/unit/test_proxy_websocket_client.py`.
- No new configuration, database migration, or dependency changes.
