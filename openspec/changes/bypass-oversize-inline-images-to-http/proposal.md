# Change: bypass-oversize-inline-images-to-http

## Why

Under default-on inline-image bridge admission (`allow-bounded-inline-images-on-bridge`,
PR #2732), any shape-valid inline `input_image` decoding above 5,000,000 bytes
fails locally with non-retryable HTTP 400 `payload_too_large`. In real Codex
sessions, a single 5,623,872-byte screenshot (for example returned in a
`custom_tool_call_output`) triggers that 400 and permanently wedges the session
on every subsequent `continue` turn while the image stays in history — forcing
operators to disable the entire inline-image bridge contract with
`CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_INLINE_IMAGES_ENABLED=false`.

The raw HTTP Responses upstream accepts these requests without the upstream
WebSocket frame limit, while inline images up to 5,000,000 decoded bytes
continue to benefit from bridge connection and prompt-cache reuse.

## What Changes

- Route requests classified as `image_too_large` (any shape-valid inline
  JPEG/PNG/WebP `input_image` decoding above 5,000,000 bytes, including encoded
  segments longer than 6,666,668 characters, anywhere in `input`) to bypass the
  HTTP responses bridge and force upstream HTTP (`upstream_stream_transport="http"`),
  instead of raising local HTTP 400 `payload_too_large`.
- Keep the existing routing metric taxonomy: record
  `http_bridge_routing{stage="bypass",reason="image"}` when within the stock
  WebSocket payload budget, or `reason="payload_size"` when above it.
- Remove the now-unused `_inline_image_too_large_error_envelope` helper and
  update `settings.py`, `helpers.py`, `streaming.py`, and `docs/routing.md`
  to match the behavior.
- Leave bounded inline images (`<= 5,000,000` decoded bytes), the 64 MiB
  complete-frame cap for admitted requests, peer close 1009 handling, and the
  `CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_INLINE_IMAGES_ENABLED=false` rollback
  unchanged.

## Capabilities

### Modified Capabilities

- `responses-api-compat`: oversize inline images bypass the HTTP responses
  bridge to forced upstream HTTP instead of returning local HTTP 400
  `payload_too_large`.

## Impact

- No new `CODEX_LB_*` settings, migrations, dashboard changes, or simplicity
  budget changes.
- Sessions carrying > 5,000,000-byte inline images succeed over upstream HTTP
  instead of wedging with 400, even under `http_downstream_transport_policy="always_websocket"`.
- Sessions carrying only `<= 5,000,000`-byte inline images retain bridge
  connection reuse and prompt-cache locality.
- Refs #2732.
