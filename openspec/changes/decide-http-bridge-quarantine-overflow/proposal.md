## Why

The quarantine registry preserves active poison entries when it crosses its soft
limit. The bounded admission proposal in #2276 combined that concern with stale
cleanup. A rejected arm must never cause an unrelated session to lose its anchor.

## What Changes

Retain bounded storage for rejected arms with classification by exact session
key and an expiry fixed when a key first enters overflow. Define saturation of
that storage separately from evidence that an anchor is dead.

## Capabilities

### Modified Capabilities

- `responses-api-compat`: isolate overflow classification from ordinary bridge
  keys and separate resource admission from anchor validity.

## Impact

HTTP bridge quarantine admission, retry-circuit fallback, and bounded reserve policy.
Scope extracted from [#2276](https://github.com/Soju06/codex-lb/pull/2276),
original work by Yannic Charlon in `66789e130`. Cleanup is carried by #2345.
