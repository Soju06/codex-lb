# responses-api-compat delta

## ADDED Requirements

### Requirement: Oversize inline images bypass the bridge to upstream HTTP

With `CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_INLINE_IMAGES_ENABLED` enabled
(default `true`), a `/v1/responses` or `/backend-api/codex/responses` request
carrying only strict base64 JPEG/PNG/WebP `input_image` URLs where at least one
decodes above 5,000,000 bytes SHALL bypass the HTTP responses bridge and force
upstream HTTP (`"http"`) instead of returning HTTP 400 `payload_too_large`.
Bounded images (`<= 5,000,000` bytes) and explicit `false` rollback are
unchanged.

#### Scenario: Oversize inline image in current turn forces upstream HTTP

- **GIVEN** the HTTP responses bridge and inline-image admission are enabled
- **AND** `http_downstream_transport_policy` is `"always_websocket"`
- **WHEN** a `/v1/responses` or `/backend-api/codex/responses` request carries an inline JPEG/PNG/WebP `input_image` decoding to 5,000,001 or 5,623,872 bytes (or an encoded segment longer than 6,666,668 characters) within the stock WebSocket payload budget
- **THEN** the request bypasses the HTTP responses bridge without opening a bridge connection
- **AND** upstream HTTP transport (`"http"`) is forced instead of returning HTTP 400 `payload_too_large`
- **AND** `http_bridge_routing{stage="bypass",reason="image"}` is recorded
- **AND** no account exclusion or error-health penalty occurs

#### Scenario: Oversize inline image nested in tool output or replayed history bypasses cleanly

- **GIVEN** the HTTP responses bridge and inline-image admission are enabled
- **WHEN** a request carries a shape-valid inline `input_image` decoding above 5,000,000 bytes nested in a `function_call_output` or `custom_tool_call_output`, or in replayed history before an assistant turn and a follow-up `continue` message
- **THEN** the request bypasses the bridge and forces upstream HTTP transport instead of failing with HTTP 400 `payload_too_large`

#### Scenario: Oversize inline image with payload over stock WebSocket budget logs payload_size

- **GIVEN** the HTTP responses bridge and inline-image admission are enabled
- **WHEN** a request carries a shape-valid inline `input_image` decoding above 5,000,000 bytes and its serialized payload estimate exceeds the stock WebSocket payload budget
- **THEN** the request bypasses the bridge and forces upstream HTTP transport
- **AND** `http_bridge_routing{stage="bypass",reason="payload_size"}` is recorded

#### Scenario: Subsequent text turn still uses the HTTP bridge

- **GIVEN** an earlier request bypassed the bridge due to an oversize inline image
- **WHEN** a follow-up request carries only text (or inline images at most 5,000,000 decoded bytes)
- **THEN** the follow-up request is admitted onto the HTTP responses bridge normally

#### Scenario: Exact 5,000,000-byte boundary stays bridged

- **GIVEN** the HTTP responses bridge and inline-image admission are enabled
- **WHEN** a request carries only inline JPEG/PNG/WebP images decoding to at most 5,000,000 bytes inclusive (within the 64 MiB frame cap)
- **THEN** the request remains admitted onto the HTTP responses bridge
