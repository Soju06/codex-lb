## Why

Reset drain groups resets 2 hours and 20 hours away into the same day bucket,
letting a later reset win on remaining quota while earlier quota expires unused.

## What Changes

- Compare reset drain candidates in whole-hour buckets relative to selection time.
- Preserve remaining-quota ordering inside a bucket and existing eligibility and reset fallback rules.
- Add public selector regressions for same-day resets and the one-hour boundary.

## Capabilities

### Modified Capabilities

- `account-routing`: define reset drain's one-hour bucket size.

## Impact

One selector sort key and its tests; no new setting, API, database, or dependency.
