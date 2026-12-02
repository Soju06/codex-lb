# account-routing Delta

## ADDED Requirements

### Requirement: A single account's rejection is not the pool's rejection

For an unbound request, the proxy MUST walk the remaining accounts after a pre-visible rate-limit, quota, or transient failure that excludes its account. The walk MUST stop on success or when no candidate remains. Its bounds MUST be the request deadline, a runaway ceiling above the largest supported pool, and progress of the request-scoped exclusion set.

#### Scenario: A usable sibling serves what one account rejected

- **GIVEN** accounts A, B and C are selectable and a request is not owner-bound
- **WHEN** account A answers the dispatch with an upstream HTTP 429 before any downstream-visible output
- **THEN** account A is excluded for this request and account B is selected
- **AND** when account B also rejects, account C is selected
- **AND** when account C serves the request the client receives that response, not account A's 429

#### Scenario: The walk is not capped at the legacy attempt constant

- **GIVEN** a pool of more than three selectable accounts
- **WHEN** the first three attempted accounts each return a pre-visible `rate_limit` failure
- **THEN** the proxy attempts a fourth account rather than surfacing the third account's failure

#### Scenario: Health is written once per attempted account

- **GIVEN** a walk that attempts five accounts before one serves the request
- **WHEN** the request completes
- **THEN** exactly five account-health writes were recorded, one per attempted account

#### Scenario: A selector that cannot make progress terminates the walk

- **GIVEN** account selection returns an account that is already in the request's excluded set
- **WHEN** the proxy evaluates the failover outcome
- **THEN** a warning is logged for the request
- **AND** the walk terminates through the pool-terminal path instead of reselecting

#### Scenario: Local capacity becomes available

- **GIVEN** a bounded wait for a local account cap
- **WHEN** capacity recovery removes the exclusion it created
- **THEN** that account may be selected again within the request budget
- **AND** the proxy does not report an exclusion-progress failure

#### Scenario: Walk termination is observable

- **WHEN** the walk ends without serving a response
- **THEN** the proxy records which of non-retryable failure, pool exhaustion, request deadline, runaway ceiling, or exclusion-progress failure ended the walk

#### Scenario: Owner-bound requests keep today's behaviour

- **GIVEN** a request bound to account A by a required previous-response owner, a file pin, turn-state ownership, or the `single_account` routing strategy
- **WHEN** account A returns a pre-visible failure
- **THEN** the proxy does not walk the pool
- **AND** the request takes the bounded same-account retry path and then surfaces account A's failure unchanged

### Requirement: A walk proves exhaustion from its own attempts

When a walk attempts every candidate offered and excludes each on usage-limit or quota evidence, the proxy MUST carry and accept that evidence at termination. The decision MUST NOT depend on a later usage refresh or on transient usage samples. If the walk cannot prove exhaustion, the persisted-state probe MUST decide.

#### Scenario: Every attempted account was exhausted

- **GIVEN** a walk that attempted every account the selector offered
- **AND** each of them was excluded on usage-limit or quota evidence
- **WHEN** the walk ends
- **THEN** the pool is treated as exhausted without waiting for any background refresh
- **AND** the client receives the canonical `usage_limit_reached` rejection

#### Scenario: A transient walk-out is not exhaustion

- **GIVEN** a walk whose attempted accounts were excluded on transient evidence rather than exhaustion evidence
- **WHEN** the walk ends
- **THEN** the walk's own evidence does not prove exhaustion
- **AND** the terminal decision falls back to the persisted-state probe

#### Scenario: A message-derived usage limit counts as exhaustion evidence

- **GIVEN** an account excluded because its rejection's message proved the usage limit rather than its error code
- **WHEN** the walk tallies its evidence
- **THEN** that exclusion counts exactly as a coded `usage_limit_reached` exclusion does

### Requirement: Pool-walk termination consults the exhaustion probe

A non-retryable failure MUST surface unchanged. Budget exhaustion MUST yield `upstream_request_timeout`. Otherwise the proxy MUST consult the exhaustion probe at most once, with ordinary selection eligibility, and combine its result with the walk's evidence. Verified exhaustion MUST yield the canonical usage-limit response with retry guidance. Otherwise the last attempted account's failure MUST surface unchanged.

#### Scenario: Every account exhausted yields the canonical pool rejection

- **GIVEN** every selectable account rejects the request with a quota or usage-limit failure
- **WHEN** the walk ends
- **THEN** the probe is consulted exactly once
- **AND** the client receives HTTP `429` with `error.code = "usage_limit_reached"` and `error.resets_at` when a reset timestamp is known
- **AND** when no authoritative reset timestamp is known, the response carries a retry hint
- **AND** the client does not receive the first rejecting account's verbatim upstream body

#### Scenario: A transient walk-out preserves the last account failure

- **GIVEN** the accounts attempted during the walk failed with `retryable_transient` failures and the probe does not report usage exhaustion
- **WHEN** the walk ends
- **THEN** the client receives the last attempted account's failure with its upstream status, error code, error body, and retry hints unchanged

#### Scenario: Drain strategies keep today's response

- **GIVEN** the configured routing strategy is a drain strategy, for which the probe declines to answer
- **WHEN** the walk ends
- **THEN** the client receives the preserved per-account failure exactly as it does today

## MODIFIED Requirements

### Requirement: Code-less upstream HTTP 429 rejections enter a short replica-local burst cooldown

When upstream answers a stream dispatch for a selected account with HTTP 429 whose error body carries no error code or type (normalized to `upstream_error`, classified `retryable_transient`) and does not describe requested-model capacity alone, the proxy MUST, at the point where account health is written for that failure, record a replica-local per-account **burst cooldown** on the account's runtime state in addition to the existing transient error penalty. The cooldown deadline MUST be `now + clamp(retry_after, 5 s, 30 s)`, where `retry_after` is the upstream `Retry-After` value and a missing value applies 5 s; a rejection that arrives while a cooldown is already active MUST extend the deadline and MUST NOT shorten it. While the cooldown is active the account MUST be treated exactly as an account in overload soft backoff wherever a NEW account is chosen for a request — fresh (unbound) selection and the sticky path's fresh binding, reallocation, or fallback pick: it MUST be dropped from a candidate pool only while at least one other candidate remains, and when the configured strategy and budget gates select none of the remaining candidates, selection MUST run again over the full pool exactly as before. The cooldown MUST NOT engage the overload isolation stage, MUST NOT feed the overload rejection window, MUST NOT move an established sticky owner, a continuity owner, or a hard-affinity owner, MUST NOT write `RuntimeState.cooldown_until`, the persisted account status, `reset_at`, or `blocked_at`, MUST NOT change the per-account failure classification or the per-account health write, and MUST NOT be exposed as a new setting.

For an **owner-bound** request the cooldown MUST NOT change the status and body returned to the client: the original rejection is surfaced after the bounded same-account backoff. For a request that is **not** owner-bound the rejection MUST NOT be surfaced from this account at all while other candidates remain; the account is excluded and the walk continues, and the client-visible status and body are decided by "Pool-walk termination consults the exhaustion probe". A capacity-only 429 MUST keep the bounded capacity retry behavior and the failed outcome write without engaging the account burst cooldown. A 429 whose rejection is a rate-limit or quota one MUST keep the existing rate-limit handling and MUST NOT engage the burst cooldown; that covers both a 429 carrying `rate_limit_exceeded`, `usage_limit_reached`, or a quota code, and a code-less 429 whose message proves the account's usage limit is spent, since an account with nothing left to give cannot be waited out on itself. The proxy MUST log a warning when the cooldown engages, naming the account under the configured redaction policy, the applied cooldown seconds, and the upstream `Retry-After` value.


#### Scenario: Cooldown steers unbound selection while a sibling exists

- **GIVEN** account A just returned a code-less HTTP 429 to a stream dispatch and account B is selectable
- **WHEN** a fresh unbound request selects an account within 5 seconds of the rejection
- **THEN** account B is selected
- **AND** a request arriving after the cooldown deadline may select account A again without any success having been recorded

#### Scenario: Single-candidate pool still serves

- **GIVEN** account A is the only selectable account and is in burst cooldown
- **WHEN** a fresh request selects an account
- **THEN** account A is selected rather than failing with `No available accounts` or an account-cap error

#### Scenario: Established sticky owner and hard continuity owners are kept

- **GIVEN** account A is in burst cooldown and account B is selectable
- **WHEN** a request whose `prompt_cache_key` already maps to account A, or a request hard-bound to account A by `previous_response_id`, a file pin, or turn-state ownership, selects an account
- **THEN** account A serves the request
- **AND** the mapping is not rebound to account B

#### Scenario: Persisted status is untouched

- **GIVEN** account A is `ACTIVE`
- **WHEN** a code-less HTTP 429 engages the burst cooldown for account A
- **THEN** the persisted status stays `ACTIVE` and `reset_at` and `blocked_at` are unchanged
- **AND** `RuntimeState.cooldown_until` and the overload rejection window for account A are unchanged
- **AND** a peer replica that has not observed the rejection may still select account A

#### Scenario: Retry-After sets the floor, clamped to 30 seconds

- **GIVEN** upstream answers with a code-less HTTP 429 carrying `Retry-After: 12`
- **WHEN** the burst cooldown is recorded
- **THEN** the cooldown lasts 12 seconds
- **AND** a `Retry-After: 120` on a later rejection yields a 30-second cooldown, and a `Retry-After: 1` yields a 5-second cooldown

#### Scenario: Coded 429 keeps the existing rate-limit handling

- **GIVEN** upstream answers a stream dispatch with HTTP 429 whose body carries `rate_limit_exceeded` or `usage_limit_reached`
- **WHEN** the proxy records account health
- **THEN** the account is marked rate-limited or cooling down as before, with its persisted status and `reset_at` written by the existing rate-limit path
- **AND** the burst cooldown is not engaged

#### Scenario: Transient penalty is still recorded

- **GIVEN** account A returns a code-less HTTP 429 and the request fails over or surfaces the failure
- **WHEN** the proxy records account health
- **THEN** the existing transient error penalty is recorded for account A exactly as before
- **AND** the burst cooldown engages alongside it
- **AND** a warning `Account burst backoff engaged` is logged with the applied seconds and the upstream `Retry-After` value

#### Scenario: Keyed stream engages the cooldown at rejection time

- **GIVEN** account A returns a code-less HTTP 429 to a stream on an API key whose usage reservation defers the health write until after settlement
- **WHEN** the rejection is observed
- **THEN** the burst cooldown for account A is engaged immediately, before the replacement dispatch or backoff wait
- **AND** the deferred transient penalty, written after settlement, does not extend the cooldown deadline

#### Scenario: A code-less 429 proving the usage limit is not a burst

- **GIVEN** upstream answers a stream dispatch with HTTP 429 carrying no error code whose message asserts the account's usage limit has been reached
- **WHEN** the proxy classifies and writes account health for it
- **THEN** it applies the rate-limit handling rather than the burst cooldown
- **AND** the request is not made to wait out a bounded same-account backoff on an account that is out of quota

#### Scenario: An unbound burst rejection walks instead of surfacing

- **GIVEN** account A returns a code-less HTTP 429 for a request that is not owner-bound and account B is selectable
- **WHEN** the proxy evaluates the failover outcome
- **THEN** the burst cooldown is engaged for account A and account A is excluded for this request
- **AND** account B is attempted
- **AND** account A's 429 is not the client-visible response while any candidate remains
