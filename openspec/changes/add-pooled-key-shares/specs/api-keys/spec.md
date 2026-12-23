## ADDED Requirements

### Requirement: Pool-relative API key limits

An unfiltered 5h or 7d total-token or cost limit MAY carry a pool share. Admission and self-service usage MUST use the lesser of the fixed cap and the summed eligible budgets multiplied by the integer percentage (1–100), rounded down. Each window MUST retain its usage and reset boundary. Ordinary fixed limits MUST remain unchanged.

#### Scenario: Counting eligible plans
- **WHEN** computing capacity for a key
- **THEN** only active, rate-limited or quota-exhausted accounts in its assignment scope that are not pending deletion MUST count
- **AND** unmapped plans MUST contribute zero

#### Scenario: Pool changes during a window
- **WHEN** a key at 50 percent has used 500 tokens and its eligible pool shrinks from two 1000-token accounts to one
- **THEN** new requests are rejected until capacity returns or the window resets
- **AND** the existing usage is preserved

#### Scenario: Concurrent reservations
- **WHEN** one request holds the remaining share
- **THEN** another request cannot reserve those same units
- **AND** releasing the first request restores the units

#### Scenario: Editing a policy
- **WHEN** a client updates a matching limit without sending the share
- **THEN** the service MUST preserve the policy
- **AND** an explicit null MUST remove the share while retaining the fixed limit

#### Scenario: Unknown model pricing
- **WHEN** a request names an unpriced model under a pool-relative cost limit
- **THEN** the service MUST reject admission before forwarding
