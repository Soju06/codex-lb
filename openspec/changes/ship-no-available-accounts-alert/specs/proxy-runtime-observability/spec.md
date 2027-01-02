## ADDED Requirements

### Requirement: Shipped alert reports a pool with no available accounts

The chart's PrometheusRule MUST include `CodexLBNoAvailableAccounts`. For each namespace and job it MUST fire when `codex_lb_accounts_available` has been 0 for five minutes while `codex_lb_accounts_total` reports at least one account. Replicas MUST be aggregated with `max`.

#### Scenario: Every account is limited

- **GIVEN** stored accounts that are all `rate_limited` or `quota_exceeded`
- **WHEN** this lasts for five minutes
- **THEN** `CodexLBNoAvailableAccounts` fires once for that namespace and job

#### Scenario: No accounts are configured

- **GIVEN** a deployment without stored accounts
- **WHEN** the alert expression is evaluated
- **THEN** `CodexLBNoAvailableAccounts` does not fire
