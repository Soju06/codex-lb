## Why

`codex_lb_accounts_available` tells operators that the pool is empty. It cannot warn them before that. The dashboard shows how much quota each account has left and when it resets, but `/metrics` does not export either value.

## What Changes

- Add `codex_lb_account_quota_remaining_percent{account_id, window}` and `codex_lb_account_quota_reset_timestamp_seconds{account_id, window}`.
- `AccountPoolMetricsScheduler` updates them in the same 15-second loop, from stored usage. No upstream request is added.
- Document both gauges and an exhaustion estimate in `docs/metrics.md`.
- No new setting, no migration, no change to routing.

## Decisions

- **Reuse the dashboard mapping.** `build_account_summaries()` already decides which windows apply to a plan, so the metric and the dashboard agree.
- **No exported time-to-exhaustion.** `predict_linear` derives it from the remaining percent with a range the operator chooses.
- **Internal account ID only.** The label matches `codex_lb_upstream_requests_total`. Emails and aliases are never exported.
- **Series end with the data.** An account that is deleted or no longer refreshed loses its series instead of keeping an old value. In multiprocess mode the client cannot remove series, so the value becomes `NaN`.

## Impact

- Affected specs: `proxy-runtime-observability` (ADDED requirements).
- Cardinality: at most three series per account for each gauge.
