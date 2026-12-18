# Change: preserve-upstream-quota-terminals

## Why

The three Responses streaming terminals reached after post-refresh retry
exhaustion omit the upstream reset timestamp even when the error contains one.
Codex receives the quota error but loses the hint for when the window reopens.

## What Changes

- Render all three exhausted-retry terminals with the same helper.
- Preserve a numeric upstream `resets_at` alongside the existing error code,
  message and response ID.

## Capabilities

- `responses-api-compat`: streaming terminals preserve the upstream reset
  timestamp after post-refresh retry exhaustion.
