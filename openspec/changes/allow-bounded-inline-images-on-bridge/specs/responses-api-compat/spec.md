# responses-api-compat delta

## ADDED Requirements

### Requirement: Bounded inline images ride the HTTP responses bridge

The HTTP responses bridge MUST admit bounded inline JPEG and PNG images when
the inline-image setting is enabled. It MUST keep admitted requests on the
bridge without size-driven rerouting or historical slimming. It MUST reject
requests over the per-image or complete-frame limit with HTTP 400
`payload_too_large`, `param=input`, and `error_type=invalid_request_error`
before sending upstream.

#### Scenario: Admission checks the whole input

- **GIVEN** `http_responses_session_bridge_inline_images_enabled` defaults to `true`
- **WHEN** a Responses request carries inline images anywhere in its input
- **THEN** each `input_image` must have a string `image_url` beginning with a case-insensitive JPEG or PNG data URL prefix and containing nonempty strict base64
- **AND** the bridge checks images in message content, tool output, and deeper nesting
- **AND** a base64 segment longer than 6,666,668 characters is over-budget without decoding

#### Scenario: Bridge connections use the frame budget for receive

- **WHEN** a WebSocket connection opens for the bridge while inline images are enabled
- **THEN** every supported adapter uses a 64 MiB receive cap, including for a connection opened by a text turn
- **AND** non-bridge callers and connections opened with inline images disabled keep their stock caps

#### Scenario: Explicit pin and health fallback still apply

- **WHEN** an operator explicitly pins upstream HTTP or recent WebSocket failures trigger the health fallback
- **THEN** those routes retain their existing logged behavior for admitted image requests

#### Scenario: Bounded inline image keeps the bridge session

- **GIVEN** the HTTP responses bridge is enabled and no inline-image env override is set
- **WHEN** a thread's turn carries inline `data:image/(png|jpeg);base64,` images each decoding to at most 5,000,000 bytes
- **THEN** the turn is served on the thread's existing bridge connection with the image bytes verbatim upstream
- **AND** `prompt_cache_key` continuity is preserved and no new upstream connection is opened for the image turn

#### Scenario: Per-image boundary is inclusive on decoded bytes

- **WHEN** a request carries one inline image decoding to exactly 5,000,000 bytes
- **THEN** it is admitted subject to the frame budget
- **WHEN** a request carries one inline image decoding to 5,000,001 bytes
- **THEN** the client receives HTTP 400 `payload_too_large` with `param=input` before any upstream send
- **AND** no bridge connection is opened and no account side effect outlives the request

#### Scenario: Over-budget image above the stock frame limit

- **GIVEN** the bridge would serve a shape-valid inline image request
- **WHEN** an image exceeds the per-image decoded budget and the request also exceeds the stock WebSocket frame budget
- **THEN** the bridge MUST return HTTP 400 `payload_too_large` with `param=input` before any upstream dispatch

#### Scenario: Multiple legal images and long history fit the frame budget

- **WHEN** a request carries several individually legal inline images plus long history and its complete serialized frame exceeds the stock websocket frame budget but stays at or below 64 MiB
- **THEN** it is locally admitted without slimming or a size-driven raw fallback

#### Scenario: Frame cap covers metadata at the final measurement

- **WHEN** an admitted request passes the early size estimate but metadata stamping pushes its final serialized frame over 64 MiB
- **THEN** the final-send measurement rejects it with 400 `payload_too_large` before the frame is sent upstream

#### Scenario: Explicit false restores the blanket image bypass

- **GIVEN** `CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_INLINE_IMAGES_ENABLED` is `false`
- **WHEN** any image-bearing request arrives
- **THEN** it bypasses the bridge and records `http_bridge_routing{stage="bypass",reason="image"}` as before
- **AND** the raw path resolves its upstream transport with no image-driven HTTP pin

#### Scenario: Unsupported shapes keep today's behavior and win over size

- **WHEN** a request carries an external `http(s)` image URL, a non-JPEG/PNG media type, malformed base64, a `file_id`/`sediment` reference, or an `image_generation` tool — including mixed with an over-budget inline sibling
- **THEN** the stock bypass or reject behavior applies, with the unsupported shape taking precedence over the per-image budget

#### Scenario: Oversize rejection leaves the lane and account healthy

- **WHEN** one image turn on a bridge-served thread is rejected as over-budget
- **THEN** its pending slot, admission registration and API-key reservation settle
- **AND** the immediately following text turn on the same thread and account proceeds normally

### Requirement: Upstream websocket close 1009 is a terminal payload error

An upstream WebSocket close carrying code 1009 MUST end the turn as
`payload_too_large`. When the failure is delivered as an error envelope,
it MUST use `invalid_request_error` and `param=input`. The bridge
and direct WebSocket relay MUST finish the turn without replay, account
rotation, exclusion, or an account error-health write. Their normal terminal
finalization MUST release pending slots, response-create gates, stream
lanes, and API-key reservations.

#### Scenario: Adapter reports a message-size close

- **WHEN** an upstream adapter reports a close carrying code 1009, including a reported local message-cap close
- **THEN** the payload error reaches the client without a retry or a masking selection failure

#### Scenario: Replacement socket reports 1009

- **WHEN** a replacement socket explicitly closes with code 1009 after a previous attempt recorded an authorization error fallback
- **THEN** the relay clears that stale fallback and surfaces `payload_too_large`

#### Scenario: Close 1009 before any event is a terminal 400

- **GIVEN** a bridge request has been dispatched on the upstream websocket
- **WHEN** the upstream closes with close code 1009 before any response event
- **THEN** the uncommitted response fails with HTTP 400 `payload_too_large`, `param=input`
- **AND** exactly one upstream dispatch happened, with no exclusion or error-health write, and the account remains selectable for the next request

#### Scenario: Close 1009 after streamed events keeps the SSE contract

- **GIVEN** a bridged stream has already emitted response events downstream
- **WHEN** the upstream closes with close code 1009
- **THEN** the stream terminates with the SSE `response.failed` envelope carrying `payload_too_large`
- **AND** no previously streamed event is duplicated or replayed

#### Scenario: Close 1009 after sequenced direct WebSocket output

- **GIVEN** the direct relay has forwarded sequence-numbered events for a pending request
- **WHEN** the upstream WebSocket closes with code 1009
- **THEN** the relay MUST close the downstream WebSocket with 1011 without emitting a synthetic terminal for the sequenced request

#### Scenario: Generic disconnects are not reclassified

- **WHEN** the upstream drops without a close frame or with the synthesized 1006, or closes cleanly with 1000
- **THEN** the existing `stream_incomplete` handling, including its bounded retry semantics, applies unchanged
