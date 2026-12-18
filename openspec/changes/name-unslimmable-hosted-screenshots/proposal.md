## Why

Hosted computer-use screenshots (`computer_call_output` items whose `output` is
a `computer_screenshot` with an inline `data:image/` URL) cannot be slimmed by
`response.create` history slimming or by compact preparation, because no
schema-valid text placeholder exists for them yet (#1950). When one makes a
request too large, both size errors stay generic. The websocket
`payload_too_large` 400 tells the caller to compact the thread, and compaction
then fails with the generic `responses_compact_input_too_large` message.
Neither says which item is the problem, so the thread looks permanently stuck.

## What Changes

- When a `response.create` still exceeds the upstream websocket budget after
  historical slimming and its input holds hosted computer screenshots with
  inline image bytes, the `payload_too_large` message also names them (item
  type and count) and tells the caller to remove them or start a new thread.
- When compact preparation fails closed and its required input holds such a
  screenshot, the `responses_compact_input_too_large` message names it the same
  way.
- Error codes, types, params and status codes do not change. Requests without
  hosted screenshots keep their current messages.
- A schema-valid placeholder for hosted screenshots (steps 1 and 2 of #1950)
  stays out of scope.

## Impact

- Affected spec: `responses-api-compat`.
- Affected code: compact preparation in `app/core/openai/requests.py`, and the
  `response.create` size guards in `app/core/clients/proxy.py` and
  `app/modules/proxy/_service/response_create.py`.
