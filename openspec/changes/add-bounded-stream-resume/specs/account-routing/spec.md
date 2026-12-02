## ADDED Requirements

### Requirement: Quota continuity retry with viable alternative

When the current account returns a trusted usage-limit terminal, CLB SHALL evaluate the remaining eligible pool before returning `account_quota_continuity_blocked`. If another eligible account exists and continuation can be safely re-established, CLB SHALL retry through the existing quota switch/rebind path within the existing budget.

#### Scenario: Current account exhausted with viable alternative

- **WHEN** the current account is exhausted and another eligible account can safely continue
- **THEN** CLB retries through the quota switch/rebind path
- **AND** it does not return `account_quota_continuity_blocked`

#### Scenario: Whole pool exhausted

- **WHEN** every eligible account is unavailable due to quota
- **THEN** CLB returns the existing pool-exhaustion error

#### Scenario: Unsafe continuity

- **WHEN** no alternative can safely re-establish continuation
- **THEN** CLB returns `account_quota_continuity_blocked`
