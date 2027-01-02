## Why

Operators cannot alert on "no account can take requests" (#2426). `populate-accounts-total-gauge` made `codex_lb_accounts_total{status}` report values and left two gaps:

- No metric says how many accounts are available. `status="active"` is not that number: routing also uses `reauth_required` accounts until their access token expires.
- The load balancer writes `rate_limited` and `quota_exceeded` without an `account_routing` bump, so those writes reach the gauge only at the next bump or restart. During a quota outage the scrape keeps reporting the accounts as `active`.

## What Changes

- Add the gauge `codex_lb_accounts_available`: accounts that are routing-eligible by status, blocking re-auth reason and token expiry. The rule is `account_is_routing_eligible()` in `app/modules/proxy/account_eligibility.py`. Request-specific filters are excluded.
- Add `AccountPoolMetricsScheduler`, which reads the accounts at startup and every 15 seconds and sets both gauges. It runs only when metrics are enabled and the Prometheus client is installed.
- Document both gauges and example alerts in `docs/metrics.md`.
- No new setting, no migration, no change to routing decisions.

## Decisions

- **A periodic read, not a bump on every limit write.** A bump would make every replica rebuild its routing snapshot on each limit write, although those statuses do not change routing availability. It would also miss token expiry, which happens without a write.
- **A periodic read, not a read per scrape.** The metrics port has no authentication, so scrape traffic must not control database load.
- **Separate from the routing snapshot.** The loop only reads accounts. It does not call `refresh_from_db()`, so enabling metrics cannot change when local routing marks are dropped.

## Known limits

- Values can be up to 15 seconds old.
- An account whose limit has reset counts as available only after a request or usage refresh stores `active` again.

## Impact

- Affected specs: `proxy-runtime-observability` (ADDED requirements).
- Affected code: `app/core/metrics/prometheus.py`, `app/modules/proxy/account_eligibility.py`, `app/modules/proxy/account_cache.py` (helper made public), `app/modules/accounts/pool_metrics_scheduler.py` (new), `app/main.py`.
