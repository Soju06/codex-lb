# Account Pool Metrics

With `CODEX_LB_METRICS_ENABLED=true` and the `metrics` extra installed, codex-lb serves Prometheus metrics at `/metrics` on `CODEX_LB_METRICS_PORT` (default `9090`). The port has no authentication, so keep it reachable only from your scraper.

Two gauges describe the account pool:

| Metric | Meaning |
| --- | --- |
| `codex_lb_accounts_total{status}` | Accounts stored with each status. Every status has a sample, `0` included. |
| `codex_lb_accounts_available` | Accounts that routing may pick, judged by status and token expiry. |

Both are updated at startup and every 15 seconds. `codex_lb_accounts_total` also updates as soon as a routing change, such as a pause, reaches the instance. If the database cannot be read, the gauges keep their last values and a warning is logged.

## What counts as available

- `active` accounts count.
- `reauth_required` accounts count until their access token expires, because routing keeps using that token. They stop counting at once when the upstream has rejected the token.
- `rate_limited`, `quota_exceeded`, `paused` and `deactivated` accounts do not count.

Available means eligible, not guaranteed. The gauge leaves out everything that depends on the request or on one instance's live state: model support, API-key account assignment, session affinity, usage limits, cooldowns, error backoff and concurrency caps.

A limited account counts again when its stored status returns to `active`. On an idle instance that can be later than its reset time, because a request or a usage refresh makes the change.

## Alerts

The Helm chart ships `CodexLBNoAvailableAccounts` when `metrics.prometheusRule.enabled` is `true`. It fires when accounts are configured and none has been available for 5 minutes. For other setups, or for a low-pool warning, add your own rules.

All replicas read the same pool. Use `max`, not `sum`, across instances:

```yaml
- alert: CodexLBNoAvailableAccounts
  expr: max(codex_lb_accounts_available) == 0
  for: 2m
- alert: CodexLBFewAvailableAccounts
  expr: max(codex_lb_accounts_available) < 2
  for: 10m
```

---

*Spec: [proxy-runtime-observability](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/proxy-runtime-observability)*
