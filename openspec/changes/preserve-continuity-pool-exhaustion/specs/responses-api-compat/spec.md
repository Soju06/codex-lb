## ADDED Requirements

### Requirement: Required continuity owners preserve proven pool exhaustion

Before dispatch, a Responses request pinned to a continuity owner SHALL report
`usage_limit_reached` only when the owner itself and the full eligible pool
have known usage exhaustion. Selection MUST keep the owner constraint for
routing while checking quota across the request's eligible accounts.

#### Scenario: Required owner and pool exhausted

- **WHEN** both the required owner and every eligible alternative are exhausted by known usage windows
- **THEN** HTTP Responses returns 429 with `error.code` and `error.type` set to `usage_limit_reached`
- **AND** a WebSocket connect failure carries the same usage-limit error
- **AND** the failure includes the pool's earliest authoritative `resets_at` when known
- **AND** the proxy does not wait for local capacity or dispatch on another account

#### Scenario: Continuity is the only constraint preventing service

- **WHEN** the required owner is exhausted and an eligible peer still has quota
- **THEN** the existing owner recovery and retirement rules apply
- **AND** the proxy does not report pool exhaustion or transfer an explicit anchor to the peer

#### Scenario: Owner unavailable without usage evidence

- **WHEN** the owner is missing, paused, requires reauthentication or cannot be looked up
- **THEN** exhaustion of other accounts does not turn the owner failure into a usage-limit error
- **AND** local limits and accepted replay ownership keep their existing contracts
