## ADDED Requirements

### Requirement: Compact owner-miss selection preserves the scoped continuity candidate

On a previous-response owner lookup miss, compact MUST establish uniqueness from continuity candidates within the API key account scope before model and availability filtering. If exactly one candidate exists, selection for the anchored request MUST require that account.

#### Scenario: Routing eligibility hides a possible owner

- **GIVEN** two scoped continuity candidates and only one eligible account
- **WHEN** compact cannot resolve the previous response owner
- **THEN** it returns the existing owner-unavailable error before account selection

#### Scenario: One possible owner

- **GIVEN** exactly one scoped continuity candidate
- **WHEN** compact selects an account after the owner lookup misses
- **THEN** it passes that candidate as the required account for the anchored request
