## 1. Routing policy and error preservation

- [x] 1.1 Include `token_expired` in `ROUTING_BLOCKED_REAUTH_REASONS` in
  `app/core/balancer/logic.py` and expose shared routing-block helpers.
- [x] 1.2 Preserve existing `reauth_required` / `deactivated` codes in
  `AuthManager._terminal_status_refresh_error` so follow-up refresh failures do
  not downgrade a routing-blocked reason back to `refresh_token_invalidated`.
- [x] 1.3 Propagate explicit upstream access-token rejection codes (such as
  `401 token_expired`) when forced refresh fails permanently, and allow soft
  sticky fallback rebinding off routing-blocked owners.

## 2. Regression tests and verification

- [x] 2.1 Add unit tests covering `token_expired` with unexpired JWT `exp`
  plus refresh-credential-only negative controls.
- [x] 2.2 Add HTTP Responses, WebSocket Responses, and cache-invalidation bus
  integration tests covering fresh selection, `401 token_expired` failover, and
  negative controls.
- [x] 2.3 Run `make lint`, `make typecheck`, contributor/budget checks, targeted
  pytest suites, and strict OpenSpec validation.
