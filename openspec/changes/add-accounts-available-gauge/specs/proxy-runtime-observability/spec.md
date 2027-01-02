## ADDED Requirements

### Requirement: Available account gauge counts routing-eligible accounts

The service MUST expose the unlabeled Prometheus gauge `codex_lb_accounts_available`. Its value MUST equal the number of stored accounts whose status is `active` or `reauth_required`, whose deactivation reason does not block routing, and, for `reauth_required`, whose access token is not known to be expired. In multiprocess mode the gauge MUST report the pool once, not once per worker.

#### Scenario: Populated pool

- **GIVEN** one `active` account and one `rate_limited` account
- **AND** three `reauth_required` accounts: one with an unexpired access token, one with an expired access token, and one whose access token the upstream rejected
- **WHEN** `/metrics` is scraped after an update
- **THEN** `codex_lb_accounts_available` is 2

#### Scenario: Empty pool

- **GIVEN** no accounts
- **WHEN** `/metrics` is scraped after an update
- **THEN** `codex_lb_accounts_available` is 0

### Requirement: Available account gauge excludes request and instance constraints

Model support, API-key assignment, affinity, usage limits, cooldown, error backoff and concurrency MUST NOT affect `codex_lb_accounts_available`.

#### Scenario: An eligible account is in cooldown

- **GIVEN** one `active` account that an instance holds in a local cooldown
- **WHEN** `/metrics` is scraped after an update
- **THEN** `codex_lb_accounts_available` is 1

### Requirement: Account pool gauges are updated periodically

While metrics are enabled and the Prometheus client is installed, every process MUST update `codex_lb_accounts_total` and `codex_lb_accounts_available` from the committed accounts at startup and every 15 seconds, without requiring an `account_routing` invalidation. The update MUST NOT change the routing-availability snapshot or its local marks. Otherwise the periodic update MUST NOT run.

#### Scenario: The load balancer limits accounts

- **GIVEN** three `active` accounts
- **WHEN** the load balancer stores one as `rate_limited` and one as `quota_exceeded` and no `account_routing` bump follows
- **THEN** after the next periodic update `codex_lb_accounts_available` is 1
- **AND** the `active`, `rate_limited` and `quota_exceeded` samples of `codex_lb_accounts_total` are each 1

#### Scenario: A token expires without a write

- **GIVEN** a `reauth_required` account counted as available
- **WHEN** its access token expires
- **THEN** the next periodic update no longer counts it as available

#### Scenario: Metrics are disabled

- **GIVEN** metrics are disabled or the Prometheus client is absent
- **WHEN** the service starts
- **THEN** no periodic account read runs

### Requirement: A failed account pool update is contained

A failed periodic update MUST be logged, MUST leave the last gauge values in place, and MUST NOT stop later updates.

#### Scenario: The database is briefly unavailable

- **WHEN** a periodic update fails
- **THEN** both gauges keep their last values
- **AND** the next successful update sets current values
