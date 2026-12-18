## ADDED Requirements

### Requirement: Durable first-touch reconciliation requires current evidence

If the proposed first-touch durable quarantine recovery path is used, revocation
MUST require successful settlement and fresh-anchor registration on a current,
zero-failure durable row with no abandonment tombstones, while preserving
newer local and independent weaker evidence. Existing remote-recovery
reconciliation MUST still revoke stale poison after accepting an
`anchor_superseded` or below-threshold non-poison replacement, including rows
with positive failure counts.

#### Scenario: A next request observes a clean durable row

- **GIVEN** settlement and registration succeeded and the accepted row is current
- **WHEN** reconciliation performs its first-touch load
- **THEN** only adopted durable poison is eligible for revocation

#### Scenario: A next request cannot accept the durable row

- **WHEN** the row is stale, unreadable, failed, or has an abandonment tombstone
- **THEN** the applicable quarantine remains
