## ADDED Requirements

### Requirement: Account inventory gauge counts accounts by status

The service MUST expose the Prometheus gauge `codex_lb_accounts_total` with one sample per `AccountStatus` value, labeled only by `status`. Each sample MUST equal the number of accounts with that committed status in the routing-availability snapshot, and a status with no accounts MUST report 0.

#### Scenario: Populated pool

- **GIVEN** two `active` accounts, one `rate_limited` account, one `paused` account, and one `deactivated` account
- **WHEN** the routing-availability snapshot is rebuilt from the database
- **THEN** `codex_lb_accounts_total{status="active"}` is 2
- **AND** the `rate_limited`, `paused`, and `deactivated` samples are 1
- **AND** the `quota_exceeded` and `reauth_required` samples are 0

#### Scenario: Empty pool

- **GIVEN** no accounts
- **WHEN** the routing-availability snapshot is rebuilt from the database
- **THEN** every `codex_lb_accounts_total` status sample is 0

### Requirement: Account inventory gauge follows the routing snapshot

The service MUST update `codex_lb_accounts_total` every time the routing-availability snapshot is rebuilt from the database, at startup and on every `account_routing` invalidation. When the Prometheus client is not installed, the update MUST be a no-op and the rebuild MUST still complete.

#### Scenario: A status empties

- **GIVEN** a previous rebuild counted one `paused` account
- **WHEN** that account is reactivated and the snapshot is rebuilt
- **THEN** the `paused` sample is 0 and the `active` sample includes the account

#### Scenario: Prometheus client absent

- **GIVEN** `prometheus_client` is not installed
- **WHEN** the routing-availability snapshot is rebuilt
- **THEN** the rebuild completes and no metric update is attempted
