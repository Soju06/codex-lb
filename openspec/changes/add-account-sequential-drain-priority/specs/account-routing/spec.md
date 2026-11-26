## MODIFIED Requirements

### Requirement: Sequential drain routing

The proxy account selector SHALL support a `sequential_drain` routing strategy. The strategy SHALL evaluate only accounts that pass the existing eligibility, model-plan, quota, cooldown, circuit-breaker, and budget-safety gates, then select the usable account with the lowest ordering key, where the ordering key SHALL be `(explicit sequential drain priority or positive infinity, effective secondary capacity, stable tie-breaker hash, account_id)`. An account with an explicit `sequential_drain_priority` SHALL be ordered before every account without one; among accounts with explicit priorities the lowest number SHALL be selected first; among accounts without an explicit priority the ordering SHALL be the effective secondary capacity ascending, then the stable tie-breaker hash, then the account id. Other routing strategies SHALL be unaffected by `sequential_drain_priority`.

#### Scenario: Lowest-capacity usable account is drained first

- **GIVEN** multiple healthy eligible accounts with different effective secondary capacities
- **AND** none of them has an explicit `sequential_drain_priority`
- **WHEN** account selection uses `sequential_drain`
- **THEN** the account with the lowest effective secondary capacity is selected

#### Scenario: Exhausted lower-capacity accounts are skipped

- **GIVEN** the lowest-capacity account has no usable quota
- **AND** no account has an explicit `sequential_drain_priority`
- **WHEN** account selection uses `sequential_drain`
- **THEN** the selector chooses the next-lowest usable capacity account

#### Scenario: Explicit priority overrides capacity order

- **GIVEN** a healthy eligible account with an explicit `sequential_drain_priority` higher than another account's capacity tier
- **WHEN** account selection uses `sequential_drain`
- **THEN** the account with the explicit priority is selected before accounts without one
- **AND** among accounts with explicit priorities the lowest number is selected first

#### Scenario: Unset priority keeps capacity ordering

- **GIVEN** one account has an explicit `sequential_drain_priority` and the others do not
- **WHEN** account selection uses `sequential_drain`
- **THEN** the account without a priority is ordered among the unset accounts by effective secondary capacity, then tie-breaker hash, then account id

## ADDED Requirements

### Requirement: Account sequential drain priority

Each account SHALL have a persisted nullable integer `sequential_drain_priority`. A null value SHALL mean unset and SHALL NOT change selection behaviour for any strategy. The accounts API SHALL expose the field in account summaries and SHALL provide `PUT /api/accounts/{account_id}/sequential-drain-priority` accepting an integer or null to set or clear it; a request for a missing or marked-for-deletion account SHALL fail with not-found, and a successful write SHALL invalidate the account selection cache. The dashboard account actions SHALL let an operator set or clear the value, treating an empty input as clear and refusing non-integer input. The field SHALL affect only the `sequential_drain` strategy.

#### Scenario: Operator sets a drain priority

- **GIVEN** an existing account with no `sequential_drain_priority`
- **WHEN** `PUT /api/accounts/{account_id}/sequential-drain-priority` is called with an integer
- **THEN** the response reports the stored value
- **AND** subsequent account summaries include it

#### Scenario: Operator clears the drain priority

- **GIVEN** an account with a stored `sequential_drain_priority`
- **WHEN** the endpoint is called with null
- **THEN** the stored value is null and summaries report null

#### Scenario: Unknown account is refused

- **WHEN** the endpoint is called for an unknown or marked-for-deletion account id
- **THEN** the request fails with not-found and no row changes

#### Scenario: Non-integer values are refused

- **WHEN** the endpoint is called with a non-integer value
- **THEN** the request fails validation and no row changes
