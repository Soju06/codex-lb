## ADDED Requirements

### Requirement: Durable first-touch reconciliation requires current evidence

If first-touch durable quarantine reconciliation is enabled, revocation MUST
require successful settlement and fresh-anchor registration. The accepted
durable row MUST be current, zero-failure and free of abandonment tombstones.
Revocation MUST preserve newer local and independent weaker evidence.

#### Scenario: A next request observes a clean durable row

- **GIVEN** settlement and registration succeeded and the accepted row is current
- **WHEN** reconciliation performs its first-touch load
- **THEN** only adopted durable poison is eligible for revocation

#### Scenario: A next request cannot accept the durable row

- **WHEN** the row is stale, unreadable, failed, or has an abandonment tombstone
- **THEN** the applicable quarantine remains
