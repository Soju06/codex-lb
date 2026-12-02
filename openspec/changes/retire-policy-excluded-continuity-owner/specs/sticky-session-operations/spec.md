## ADDED Requirements

### Requirement: A policy-excluded continuity owner is retired on the same terms as an unavailable one

The proxy MUST retire a policy-excluded owner only when the owner is unavailable beyond
the request deadline and a verified full resend retains the prior conversation. Otherwise
the proxy MUST retain the owner and return the original routing error.

#### Scenario: Rate-limited owner excluded by its routing policy

- **GIVEN** a bridged thread whose owner is rate limited with a reset horizon after the
  request's deadline
- **AND** account selection reports that owner as outside the eligible account policy
- **AND** the request includes a verified full resend
- **WHEN** the turn fails with that policy conflict
- **THEN** the owner is retired and the turn is served on a healthy account within the same
  request

#### Scenario: Healthy owner excluded by policy

- **GIVEN** a bridged thread whose owner is active
- **WHEN** the turn fails because that owner is outside the eligible account policy
- **THEN** no retirement is recorded
- **AND** the turn fails closed with the policy-conflict error

#### Scenario: Delta-only continuation needs the previous owner

- **GIVEN** a completed turn and a policy-excluded owner
- **WHEN** the client sends a follow-up without the prior conversation
- **THEN** the original policy-conflict error is returned and the durable owner is retained
- **AND** no replacement receives the delta
