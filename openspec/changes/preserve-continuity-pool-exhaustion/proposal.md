## Why

A pinned Responses turn can return a 502 when every eligible account has run
out of quota. Codex needs the structured 429 to recognize the limit and resume
at the reported reset time (#2885).

## What Changes

- Check pool exhaustion before ownership narrows the eligible accounts to one.
- Preserve proven usage failures through HTTP and WebSocket selection.
- Keep existing fallback and fail-closed behavior for owner-only failures.

## Capabilities

### Modified Capabilities

- `responses-api-compat` covers selection with a required continuity owner.

## Impact

Affects failed account selection and Responses error mapping. No new settings,
dependencies, schema changes or upstream traffic.
