## Why

Issue #1976 documents two defects that can starve staggered idle warm-up for non-zero slots when an unused rolling short window reports a sliding `reset_at` (`now + window_seconds` on each refresh) or when long-window-only accounts participate in the short-window stagger cohort.

## What Changes

- Detect unstarted sliding `reset_at` samples and anchor staggered idle slot calculation to a deterministic wall-clock grid (`floor(now / window_seconds) * window_seconds`) while retaining the observed `reset_at` (and grid-cycle deduplication) so durable deduplication holds once the pre-start establishes a fixed window.
- Exclude accounts whose observed usage shows a long window (`window_minutes > 1440`) or long-window-only usage from the short-window stagger cohort in both `LimitWarmupService` and the scoped `UsageRefreshScheduler` without adding cross-account `usage_history` reads per slice.
- Add unit and scheduler integration regressions covering sliding `reset_at` across 60s ticks, mixed short/weekly cohorts, fixed-window controls, and durable deduplication after window stabilization.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `usage-refresh-policy`: Anchor sliding staggered-idle cycles to a deterministic wall-clock grid and build the stagger cohort only from short-window-eligible accounts.

## Impact

Backend limit warm-up service and usage refresh scheduler, plus unit/integration regression tests. No database migration, API, settings, or frontend changes.
