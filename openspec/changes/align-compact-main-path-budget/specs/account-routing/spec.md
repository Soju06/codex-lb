## ADDED Requirements

### Requirement: Compact response-create leases honor their established request deadline

The account lease TTL remains a lower bound for stale-lease reclaim. A compact `response_create` lease MUST NOT be reclaimed before its already-established request deadline, even when that deadline is later than the normal lease TTL. This qualifies the existing routing requirement that a new lease TTL applies to every existing lease: the rule applies to ordinary noncompact `response_create` leases, while compact leases retain their request-deadline protection. Stream leases are unchanged.

#### Scenario: New lease TTL applies to an ordinary noncompact lease

- **GIVEN** an ordinary noncompact `response_create` lease acquired under an earlier TTL
- **WHEN** a new lease TTL is applied at the next stale-lease reclaim pass
- **THEN** the new TTL is evaluated against the lease acquisition time
- **AND** compact request-deadline protection does not change this behavior
#### Scenario: Compact lease waits for its established deadline

- **GIVEN** a compact `response_create` lease with a 900-second request deadline and a 600-second lease TTL
- **WHEN** the lease is 700 seconds old and a stale-lease reclaim pass runs
- **THEN** the lease is not reclaimed before its established request deadline
- **AND** the TTL remains a lower bound, so reclaim is not permitted before 900 seconds
- **AND** stream leases remain unchanged
