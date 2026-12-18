## ADDED Requirements

### Requirement: Leased-token routing pressure scales in percentage points

When deriving `AccountState` routing usage from runtime leases, `leased_token_pressure_pct` MUST be computed in percentage points as `lease_token_weight * leased_tokens / max_lease_estimate`, where `max_lease_estimate` is the bounded single-request token lease estimate (`10,240` tokens), without dividing tokens by plan credit capacity. Runtime pressure alone MUST NOT push an account with persisted usage below `100%` to `100%`.

#### Scenario: One open stream lease adds proportional pressure on Plus

- **GIVEN** two active Plus accounts at `95%` and `38%` persisted weekly usage with similar reset times
- **AND** each account holds one open stream lease estimating `10,240` tokens under default `lease_token_weight = 1.0` and `inflight_penalty_pct = 2.5`
- **WHEN** `relative_availability` evaluates both candidates
- **THEN** each open stream adds `3.5` percentage points of effective pressure (`98.5%` and `41.5%`)
- **AND** the `38%` account is selected over the `95%` account

#### Scenario: Runtime pressure alone does not saturate below-100% usage

- **GIVEN** an active account whose persisted usage is below `100%`
- **AND** concurrent in-flight or leased-token pressure exceeds `100% - persisted_used_percent`
- **WHEN** `_state_from_account` computes effective usage percentages
- **THEN** the effective usage percentage remains strictly below `100%`

### Requirement: Zero-score relative availability ranks by persisted usage

When every candidate under `relative_availability` scores zero (or produces zero total draw weight), the fallback selector MUST rank candidates by persisted usage (`persisted_secondary_used_percent`, then `persisted_used_percent`) before `last_selected_at`, `account_id`, or `selection_seed`.

#### Scenario: Zero-score fallback prefers lower persisted usage over recency or id

- **GIVEN** two active accounts both have `100%` effective secondary usage so `relative_availability` scores both at zero
- **AND** one account has `38%` persisted weekly usage with a newer `last_selected_at` and higher `account_id` while the other has `95%` persisted weekly usage
- **WHEN** `relative_availability` selects an account (unseeded or seeded)
- **THEN** the `38%` account is selected
