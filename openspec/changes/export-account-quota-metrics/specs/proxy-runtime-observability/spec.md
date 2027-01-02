## ADDED Requirements

### Requirement: Account quota gauges report remaining quota and reset time

The service MUST expose the gauges `codex_lb_account_quota_remaining_percent` and `codex_lb_account_quota_reset_timestamp_seconds`, labeled only by `account_id` and `window` (`primary`, `secondary` or `monthly`). The windows and percentages MUST follow the account summary shown on the dashboard. Labels MUST NOT contain an email or alias.

#### Scenario: An account reports two windows

- **GIVEN** an `active` account with 30% of its 5-hour window and 85% of its weekly window used
- **WHEN** the gauges are updated
- **THEN** the `primary` remaining percent is 70 and the `secondary` remaining percent is 15
- **AND** each window has its reset time

#### Scenario: The stored window has reset

- **GIVEN** a stored window whose reset time has passed
- **WHEN** the gauges are updated
- **THEN** that window has no quota series until usage is refreshed

### Requirement: Account quota gauges do not keep stale accounts

Only `active`, `rate_limited` and `quota_exceeded` accounts MUST have quota series. When an account leaves that set or is deleted, the next update MUST remove its series, or set them to `NaN` in multiprocess mode. A failed pool gauge update MUST NOT prevent the quota gauge update.

#### Scenario: An account is paused

- **GIVEN** an account with quota series
- **WHEN** it is paused and the gauges are updated
- **THEN** its quota series are gone
