## Why

Quota counters move in whole percents, but usage is recorded far more often. The per-row EWMA treats every flat row as a zero-rate sample, so a real step decays to nothing within minutes. An account burning 12% a day reads 9% with hourly rows, 2.7% with ten-minute rows and 0% with one-minute rows. The dashboard then shows it as safe with no exhaustion time.

## What Changes

- Measure account depletion and the weekly forecast from positive quota movement over the last six hours, with a half-hour minimum span.
- Read every row in that window instead of a 64-row EWMA tail.
- Remove the EWMA helpers, which have no other user.

## Impact

Dashboard overview and projections only. No API, setting or schema change. Account selection does not use these values. A single step seen moments ago is now spread over at least half an hour instead of being extrapolated from one interval. An account without two comparable rows in the last six hours reports no depletion.
