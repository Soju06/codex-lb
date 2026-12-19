## Why

The #2276 draft changed when durable-only poison becomes eligible for revocation.
#2345 preserves immediate recovery after successful settlement and fresh-anchor
registration, while protecting evidence from newer local failures.

## What Changes

Review a first-touch reconciliation policy separately. Preserve the existing
completion behavior while proposing the minimum checks for any future
first-touch revocation.

## Capabilities

### Modified Capabilities

- `responses-api-compat`: durable-only quarantine reconciliation after completed
  settlement and fresh-anchor registration.

## Impact

Draft OpenSpec only. Derived from [#2276](https://github.com/Soju06/codex-lb/pull/2276)
by Yannic Charlon, notably `66789e130` and `30a3be76b`. Independent of overflow
admission policy.
