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
- **AND** an unexhausted short window does not contribute a reset time

#### Scenario: Weekly funding filters out the required owner

- **WHEN** weekly-first selection removes the owner and every eligible account has confirmed usage exhaustion
- **THEN** the proxy reports the usage limit even with an existing hard session mapping
- **AND** the mapping stays unchanged and no unfunded account is admitted
- **AND** a full short window counts even if the account has weekly quota or purchased credits
- **AND** a weekly sample in the primary slot never counts as a separate short window
- **AND** a window that has reset by selection time contributes neither exhaustion nor a reset time
- **AND** missing weekly evidence cannot establish pool exhaustion
- **AND** a long window covered by usable credits contributes neither exhaustion nor a reset, even during cooldown

#### Scenario: An existing WebSocket rechecks a pinned turn

- **WHEN** owner revalidation on a reused socket proves pool exhaustion before dispatch
- **THEN** the turn receives a `response.failed` event with error type and code `usage_limit_reached`
- **AND** the error carries the authoritative reset when known and the turn is not sent upstream

#### Scenario: A pending owner-bound turn loses its connection before output

- **WHEN** reconnect proves pool exhaustion for the turn being replayed
- **THEN** its terminal error retains the usage-limit code, type and any authoritative reset
- **AND** cleanup does not reuse the turn's quota result for other pending requests

#### Scenario: Continuity is the only constraint preventing service

- **WHEN** the required owner is exhausted and an eligible peer still has quota
- **THEN** the existing owner recovery and retirement rules apply
- **AND** the proxy does not report pool exhaustion or transfer an explicit anchor to the peer

#### Scenario: Owner unavailable without usage evidence

- **WHEN** the owner is missing, paused, requires reauthentication or cannot be looked up
- **THEN** exhaustion of other accounts does not turn the owner failure into a usage-limit error
- **AND** local limits and accepted replay ownership keep their existing contracts
