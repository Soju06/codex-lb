## MODIFIED Requirements

### Requirement: Reset drain routing
The proxy account selector SHALL support `reset_drain` for accounts passing the existing eligibility, model-plan, quota, cooldown, circuit-breaker, and budget-safety gates. It SHALL prefer the earliest whole-hour reset bucket relative to selection time, using the secondary reset or primary reset when secondary reset data is unavailable. Within a bucket it SHALL prefer the account with more remaining usable quota.

#### Scenario: Soonest resetting usable account is selected
- **GIVEN** multiple healthy eligible accounts with usable quota
- **AND** their secondary quota windows reset in different whole-hour buckets
- **WHEN** account selection uses `reset_drain`
- **THEN** the usable account in the earliest reset bucket is selected

#### Scenario: Earlier same-day reset outranks remaining quota
- **GIVEN** two healthy eligible accounts reset in 2 hours and 20 hours respectively
- **AND** the account resetting in 2 hours has less remaining usable quota
- **WHEN** account selection uses `reset_drain`
- **THEN** the account resetting in 2 hours is selected

#### Scenario: Whole-hour boundary separates reset buckets
- **GIVEN** two healthy eligible accounts reset in 3599 seconds and 3600 seconds respectively
- **WHEN** account selection uses `reset_drain`
- **THEN** the account resetting in 3599 seconds is selected regardless of the other account's higher remaining quota

#### Scenario: Same-reset accounts drain higher remaining quota first
- **GIVEN** multiple healthy eligible accounts in the same whole-hour reset bucket
- **WHEN** account selection uses `reset_drain`
- **THEN** the account with more remaining usable quota is selected
