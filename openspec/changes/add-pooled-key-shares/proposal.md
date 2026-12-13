## Why

A key shared across devices should be able to use a fraction of a changing pool without pinning accounts. Account-wide reserves affect unrelated clients.

## What Changes

- Add an optional percentage and operator-calibrated per-plan budgets to existing five-hour and seven-day token or cost limits.
- Evaluate the key's pool at admission and on self-service reads, preserving the fixed ceiling, counters, reservation lifecycle and routing.

## Capabilities

### Modified Capabilities

- `api-keys`: pool-relative limits for one consumer key.

## Impact

One nullable limit column, API-key management payloads, usage reads and admission. No new settings. No provider quota guarantee or cross-key identity inference.
