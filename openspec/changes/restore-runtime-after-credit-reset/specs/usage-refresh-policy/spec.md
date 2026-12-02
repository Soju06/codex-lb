## ADDED Requirements
### Requirement: Confirmed reset restores existing router eligibility
A confirmed credit reset with fresh available quota SHALL restore eligibility in the existing router without pause/reactivate or restart. Recovery SHALL preserve manual pauses, authentication blocks, newer failures and non-quota backoff.
#### Scenario: Same router after reset
- **WHEN** a quota-limited account successfully redeems a reset and fresh usage confirms recovery
- **THEN** the same router SHALL select that account without retaining the recovered quota cooldown
#### Scenario: Unrelated block
- **WHEN** reset fails or the account has a newer or non-quota block
- **THEN** recovery SHALL NOT clear that block
#### Scenario: Delayed live sample
- **WHEN** a live sample queued before the reset refresh is persisted afterward
- **THEN** its observation timestamp SHALL retain its earlier ordering and SHALL NOT supersede newer reset usage
- **AND** genuinely newer live usage SHALL remain authoritative
- **AND** a newer exhausted observation SHALL retain its timestamp even if it matches the last committed live sample
- **AND** coalescing SHALL NOT suppress a newer observation using a fingerprint superseded by a committed snapshot
#### Scenario: Duplicate live sample at queue capacity
- **WHEN** a full queue receives an exact duplicate of its last pending sample for the same identity and coalescing is enabled
- **THEN** the pending sample SHALL retain the newer observation time without evicting another sample
#### Scenario: Successful usage retry
- **WHEN** an attempt fails with a retryable transport or authentication error and a later attempt succeeds
- **THEN** the stored observation timestamp SHALL be the start of the successful attempt
#### Scenario: Ambiguous relative deadline
- **WHEN** only a relative reset duration is supplied for the blocked window
- **THEN** processing delay SHALL NOT be accepted as evidence that its absolute deadline moved
#### Scenario: Optional usage metadata
- **WHEN** a refreshed primary window omits its duration or an older fetch supplied a secondary row
- **THEN** valid primary evidence SHALL remain usable, and only windows recorded together in the newest snapshot SHALL constrain runtime recovery
#### Scenario: Available sibling without a deadline
- **WHEN** a confirmed reset restores the account and a fresh available window supplies a future reset deadline while an available sibling omits its deadline
- **THEN** the existing router SHALL retire the recovered quota cooldown without requiring a deadline from the sibling
