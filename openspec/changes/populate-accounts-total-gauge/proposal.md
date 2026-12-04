## Why

`codex_lb_accounts_total{status}` is declared in `app/core/metrics/prometheus.py` and exported on the metrics port, and the Helm dashboard's Account Status panel queries it, but no code sets it. A scrape shows the metric's `# HELP` and `# TYPE` lines and no samples, whether the account pool is empty or populated (#2426). Operators have no account inventory metric to alert on.

## What Changes

- `RoutingAvailabilityCache.refresh_from_db()` in `app/modules/proxy/account_cache.py` sets `codex_lb_accounts_total{status}` from the account statuses it already loads: one sample per `AccountStatus` value, with 0 for statuses that have no accounts.
- The update is skipped when `prometheus_client` is not installed, the same as every other metric.
- No new setting, no migration, no change to routing decisions.

## Known limits

- The snapshot is rebuilt at startup and on every `account_routing` invalidation. `LoadBalancer._persist_state()` writes `rate_limited` and `quota_exceeded` through `AccountsRepository.update_status()` without an `account_routing` bump, because those statuses do not change routing availability. Those two counts therefore update at the next bump or restart, not at the moment the load balancer writes them.
- The optional routing-eligible availability gauge discussed in #2426 is not part of this change.

## Impact

- Affected specs: `proxy-runtime-observability` (ADDED requirement for the account inventory gauge).
- Affected code: `app/modules/proxy/account_cache.py`.
- Tests: `tests/unit/test_account_cache_metrics.py` (new).
