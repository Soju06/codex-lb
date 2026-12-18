## Why

A local client cannot opt into an account-scoped API key while the proxy still accepts existing clients without keys. The deployment must require keys globally before any client can use that scope.

## What Changes

- Validate explicitly supplied Codex-LB bearer keys on protected routes even when keys are optional.
- Apply the same key and scope to a signed request forwarded to a bridge owner.
- Preserve the locality rules and existing behavior for clients using other credentials or no credentials.

## Capabilities

### Modified Capabilities

- `api-keys`: Specify optional key validation on protected HTTP and WebSocket routes.

## Impact

Proxy authentication and internal bridge authentication share the same key validation. No schema or settings change is required.
