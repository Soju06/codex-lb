## Why

The chart's `values.yaml` says the PrometheusRule includes an alert for "all accounts exhausted", but the template has no such rule. Operators who enable the bundled alerts are not told when the pool cannot serve requests. `codex_lb_accounts_available` (`add-accounts-available-gauge`) makes the alert possible.

## What Changes

- Add `CodexLBNoAvailableAccounts` to the chart's PrometheusRule.
- Correct the `values.yaml` comment so it lists the alerts the template contains. It also named a circuit-breaker alert that does not exist.

## Decisions

- The alert needs at least one stored account. A deployment that only uses model sources has no accounts and must not page.
- `max` aggregates replicas, because they all report the same pool.

## Impact

- Affected specs: `proxy-runtime-observability` (ADDED requirement).
- Only installs with `metrics.prometheusRule.enabled=true` change. The default stays `false`.
