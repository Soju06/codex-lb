## Why

Issue #2442 showed that an account in `reauth_required` carrying `deactivation_reason`
for `token_expired` (`Authentication token expired - re-login required`) stayed
request-routable whenever its stored access token's JWT `exp` was still in the
future. Fresh Codex HTTP and WebSocket routing continued selecting that account and
binding soft sticky keys to it, causing repeated upstream `token_expired` failures.
Additionally, a warning account whose refresh failed earlier with a refresh-credential
reason could fail forced refresh after an upstream `401 token_expired` rejection
without updating its reason to block subsequent routing.

## What Changes

- Include `token_expired` (`Authentication token expired - re-login required`) in
  `ROUTING_BLOCKED_REAUTH_REASONS` so `reauth_required` accounts with `token_expired`
  stop receiving new routes, bridge reuse, and cache availability immediately even
  when the stored JWT `exp` is still in the future.
- Preserve existing permanent codes in `AuthManager._terminal_status_refresh_error` so
  a follow-up terminal refresh error does not overwrite a routing-blocked reason
  back to `refresh_token_invalidated`.
- Preserve explicit upstream routing-blocked access rejections (such as
  `401 token_expired`) when forced refresh fails permanently, and allow soft sticky
  reallocation when the pinned owner is routing-blocked.
- Preserve routability for refresh-credential-only `reauth_required` accounts whose
  access token has not been rejected or expired, and preserve hard-owner invariants.
- Add unit and HTTP/WebSocket integration regression tests.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `account-routing`: exclude `reauth_required` accounts with `token_expired` (whether
  persisted initially or confirmed via upstream `401 token_expired` plus permanent
  forced-refresh failure) from new selection and bridge reuse regardless of local
  JWT `exp`, while preserving refresh-token-only warning routability.

## Impact

Balancer routing-block reasons, auth-manager terminal error mapping, forced-refresh
401 health attribution, soft sticky rebind on routing-blocked owners, and unit plus
HTTP/WebSocket/invalidation integration tests. No schema, setting, dependency, or
dashboard changes.
