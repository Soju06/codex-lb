## 1. Reproduce and fix

- [x] 1.1 Detect sliding `reset_at` samples and anchor staggered idle evaluation to a wall-clock grid while preserving durable deduplication across window stabilization.
- [x] 1.2 Exclude long-window-only accounts from the staggered idle cohort in `LimitWarmupService` and `UsageRefreshScheduler` while keeping slice `usage_history` queries scoped to the selected account.

## 2. Verify

- [x] 2.1 Add unit and integration regressions for sliding `reset_at` non-zero slots, mixed short/weekly cohorts, fixed-window control, and post-prestart durable dedupe.
- [x] 2.2 Run lint, typecheck, simplicity/contributor checks, OpenSpec validation, and warmup test suites.
