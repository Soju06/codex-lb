# Preserve account health on unsupported reasoning effort

## Why

An upstream HTTP 400 for an unsupported reasoning effort already reaches the client unchanged, but the proxy records a transient account error. Repeating the same invalid request can therefore back off an otherwise healthy account.

## What Changes

- Treat an explicit upstream HTTP 400 with the exact error code `unsupported_value` and parameter `reasoning.effort` as account-neutral.
- Preserve the original downstream HTTP 400 error and do not retry. Keep unrelated errors unchanged.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `account-routing`: Account-health treatment of upstream HTTP reasoning-effort validation errors.

## Impact

Subscription-backed HTTP streaming error handling and its OpenAI-compatible Chat Completions regression coverage. No settings, dependencies, or data changes.
