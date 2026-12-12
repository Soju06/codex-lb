## ADDED Requirements

### Requirement: Routed account probe cleanup is bounded

After a routed Force Probe or quota recovery wake, the shared probe transport MUST independently bound response release and client closure to five seconds each. It MUST attempt client closure even if response release times out. A cleanup deadline MUST preserve the observed upstream status and any caller cancellation.

#### Scenario: Routed response release stalls

- **GIVEN** the routed account probe received upstream status headers
- **WHEN** response release exceeds its cleanup deadline
- **THEN** the owning client is still given its own deadline for closure
- **AND** the probe preserves the upstream status for an active caller and propagates cancellation for a cancelled caller
