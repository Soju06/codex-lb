# Account Pool Metrics

With `CODEX_LB_METRICS_ENABLED=true` and the `metrics` extra installed, codex-lb serves Prometheus metrics at `/metrics` on `CODEX_LB_METRICS_PORT` (default `9090`). The port has no authentication, so keep it reachable only from your scraper.

Two gauges describe the account pool:

| Metric | Meaning |
| --- | --- |
| `codex_lb_accounts_total{status}` | Accounts stored with each status. Every status has a sample, `0` included. |
| `codex_lb_accounts_available` | Accounts that routing may pick, judged by status and token expiry. |

Both are updated at startup and every 15 seconds. `codex_lb_accounts_total` also updates as soon as a routing change, such as a pause, reaches the instance. If an update fails, the gauges keep their last values and `Account pool metrics update failed` is logged.

With several workers in one instance (`PROMETHEUS_MULTIPROC_DIR`), each worker exports its own `codex_lb_accounts_total` series with a `pid` label. All of them describe the same pool, so take the maximum per status and do not sum workers: `max by (namespace, job, status) (codex_lb_accounts_total)`.

## What counts as available

- `active` accounts count.
- `reauth_required` accounts count until their access token expires, because routing keeps using that token. When the upstream has rejected the token, they stop counting at the next update, before it expires. If the expiry cannot be read, they keep counting.
- `rate_limited`, `quota_exceeded`, `paused` and `deactivated` accounts do not count.

Available means eligible, not guaranteed. The gauge leaves out everything that depends on the request or on one instance's live state: model support, API-key account assignment, session affinity, usage limits, cooldowns, error backoff and concurrency caps.

A limited account counts again when its stored status returns to `active`. On an idle instance that can be later than its reset time, because a request or a usage refresh makes the change.

## Quota per account

| Metric | Meaning |
| --- | --- |
| `codex_lb_account_quota_remaining_percent{account_id, window}` | Percent of the window that is left, as on the dashboard. |
| `codex_lb_account_quota_reset_timestamp_seconds{account_id, window}` | Unix time of the next reset. Absent when unknown. |

`window` is `primary` (5 hours), `secondary` (weekly) or `monthly`. An account has series only for the windows its plan reports. Once a window resets, its series are absent until usage is refreshed. Only `active`, `rate_limited` and `quota_exceeded` accounts have series, because usage is not refreshed for the others. `account_id` is the internal account ID, never the email.

Prometheus can estimate the time to exhaustion from the trend, for example accounts that would use up their weekly window within a day:

```
predict_linear(codex_lb_account_quota_remaining_percent{window="secondary"}[6h], 86400) < 0
```

The estimate is rough right after a reset, when the value jumps back up.

## Alerts

All replicas of a deployment read the same pool. Use `max`, not `sum`, across them, and group by the labels that identify a deployment in your scrape setup:

```yaml
- alert: CodexLBNoAvailableAccounts
  expr: max by (namespace, job) (codex_lb_accounts_available) == 0
  for: 2m
- alert: CodexLBFewAvailableAccounts
  expr: max by (namespace, job) (codex_lb_accounts_available) < 2
  for: 10m
```

A replica that cannot read the database keeps its last value. If that value is above 0, `max` hides an empty pool until the replica recovers, so also watch the logs for `Account pool metrics update failed`.

---

*Spec: [proxy-runtime-observability](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/proxy-runtime-observability)*
