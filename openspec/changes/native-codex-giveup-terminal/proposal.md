## Why

The native Codex HTTP Responses path can commit a 200 response, forward a
substantial upstream prefix, and then exhaust codex-lb's transport retries.
The retry layer currently suppresses its synthetic transport terminal for native
clients. The public normalizer then sees only EOF and raises
`ProxyResponseError`, so the client receives no `response.failed` event and
reconnects blindly.

The concrete incident was request
`b81d9e10-59bd-47fb-b642-5f99dfe459d8`: 18 chunks / 111,687 bytes were
delivered before `responses_stream_terminal_delivery` recorded
`exception_before_terminal` at the normalizer's missing-terminal raise.

## What Changes

- Preserve the internal synthetic transport marker when a native stream has
  already become downstream-visible, and also when account attempts are
  exhausted before the first visible frame.
- Deliver one native `response.failed` with the original transport code and
  message for marked exhaustion or an equivalent raised transport error.
  Do not relabel it as quota exhaustion or invent a retry delay.
- Keep an unmarked raw EOF on the existing native abort path, preserve local
  pre-dispatch refusals, and leave non-native Responses shaping unchanged.

## Impact

- Affected capability: `responses-api-compat`.
- Affected code: native HTTP Responses retry and normalization.
- No new setting, migration, dependency, WebSocket relabel, or deployment
  topology change.
- Regression coverage exercises marked and raised transport failure, raw EOF,
  local refusals, and non-native behavior.
