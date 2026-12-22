# account-routing Specification

## Purpose
Defines how the proxy chooses which account serves a request and how upstream feedback changes that choice. It covers the selection strategies operators can pick (relative availability, sequential and reset drain, single-account, manual and additional-quota policies, reset-window preference), how rate-limit, overload, and error signals scope penalties to the responsible account, and which of those signals must be shared across replicas versus kept replica-local. The goal is to spend pooled quota deliberately while never leaving a request routed to an account that cannot serve it.

## Requirements

### Requirement: Relative availability routing

The proxy account selector SHALL support a `relative_availability` routing strategy. The strategy SHALL evaluate only accounts that have passed the existing eligibility, health-tier, model-plan, quota, cooldown, circuit-breaker, and budget-safety gates. Re-authentication-required accounts SHALL be treated as hard-blocked routing candidates, the same as paused and deactivated accounts. For each candidate, it SHALL compute a raw score from remaining secondary-window credits divided by seconds until the secondary-window reset, using bounded fallbacks for unknown or near-immediate reset times, and SHALL select from the highest weighted candidates according to the configured power and top-K cutoff.

#### Scenario: Soon-resetting usable credits are preferred
- **GIVEN** two healthy eligible accounts with equal remaining secondary credits
- **AND** one account's secondary window resets sooner
- **WHEN** account selection uses `relative_availability`
- **THEN** the sooner-resetting account receives the higher relative-availability score

#### Scenario: Relative availability preserves canonical gates
- **GIVEN** one account is paused, reauth-required, deactivated, rate-limited, quota-exceeded, cooling down, or outside the requested model plan
- **WHEN** account selection uses `relative_availability`
- **THEN** that account is not selected by the relative-availability strategy

### Requirement: Relative availability dashboard tuning
Dashboard settings SHALL expose `relative_availability_power` and `relative_availability_top_k` alongside the routing strategy. The backend SHALL validate power as positive and top-K as an integer from 1 through 20. The dashboard UI SHALL reject non-integer top-K input without truncating decimal values.

#### Scenario: Sticky fallback uses configured tuning
- **GIVEN** a sticky request has no usable pinned account
- **AND** relative-availability routing is enabled with non-default power or top-K settings
- **WHEN** the load balancer falls back to fresh selection
- **THEN** it applies the configured relative-availability power and top-K values

#### Scenario: Decimal top-K input is rejected
- **WHEN** an operator enters `1.5` for relative availability top-K
- **THEN** the dashboard does not enable saving that value as `1`

### Requirement: Relative availability logs avoid raw account emails
Relative-availability selection diagnostics SHALL identify accounts using stable internal account IDs or another non-PII identifier. They SHALL NOT emit raw account emails in candidate, top-K, winner, or hot-path selected-account logs.

#### Scenario: Candidate logs use account IDs
- **WHEN** relative-availability routing logs candidate or winner diagnostics
- **THEN** the log message includes the candidate account ID
- **AND** the log message does not include the account email address

### Requirement: Sequential drain routing
The proxy account selector SHALL support a `sequential_drain` routing strategy. The strategy SHALL evaluate only accounts that pass the existing eligibility, model-plan, quota, cooldown, circuit-breaker, and budget-safety gates, then select the usable account with the lowest effective secondary capacity before moving to higher-capacity accounts.

#### Scenario: Lowest-capacity usable account is drained first
- **GIVEN** multiple healthy eligible accounts with different effective secondary capacities
- **WHEN** account selection uses `sequential_drain`
- **THEN** the account with the lowest effective secondary capacity is selected

#### Scenario: Exhausted lower-capacity accounts are skipped
- **GIVEN** the lowest-capacity account has no usable quota
- **WHEN** account selection uses `sequential_drain`
- **THEN** the selector chooses the next-lowest usable capacity account

### Requirement: Reset drain routing
The proxy account selector SHALL support `reset_drain` for accounts passing the existing eligibility, model-plan, quota, cooldown, circuit-breaker, and budget-safety gates. It SHALL prefer the earliest whole-hour reset bucket relative to selection time, using the secondary reset or primary reset when secondary reset data is unavailable. Within a bucket it SHALL prefer the account with more remaining usable quota.

#### Scenario: Soonest resetting usable account is selected
- **GIVEN** multiple healthy eligible accounts with usable quota
- **AND** their secondary quota windows reset in different whole-hour buckets
- **WHEN** account selection uses `reset_drain`
- **THEN** the usable account in the earliest reset bucket is selected

#### Scenario: Earlier same-day reset outranks remaining quota
- **GIVEN** two healthy eligible accounts reset in 2 hours and 20 hours respectively
- **AND** the account resetting in 2 hours has less remaining usable quota
- **WHEN** account selection uses `reset_drain`
- **THEN** the account resetting in 2 hours is selected

#### Scenario: Whole-hour boundary separates reset buckets
- **GIVEN** two healthy eligible accounts reset in 3599 seconds and 3600 seconds respectively
- **WHEN** account selection uses `reset_drain`
- **THEN** the account resetting in 3599 seconds is selected regardless of the other account's higher remaining quota

#### Scenario: Same-reset accounts drain higher remaining quota first
- **GIVEN** multiple healthy eligible accounts in the same whole-hour reset bucket
- **WHEN** account selection uses `reset_drain`
- **THEN** the account with more remaining usable quota is selected

### Requirement: Single-account routing
The proxy routing layer SHALL support a `single_account` routing strategy configured by `single_account_id`. When enabled, the proxy SHALL route only through the configured account if that account exists, is available, and matches the requested model-plan scope. If the setting is missing, unavailable, or incompatible with the request, the proxy SHALL fail the request with a routing error instead of silently falling back to another account.

#### Scenario: Configured account serves matching traffic
- **GIVEN** `single_account` routing is enabled with a configured available account
- **AND** the account matches the requested model-plan scope
- **WHEN** the proxy selects an account
- **THEN** the configured account is selected

#### Scenario: Missing or unavailable selected account does not fall back
- **GIVEN** `single_account` routing is enabled
- **AND** the configured account is missing, unavailable, exhausted, or outside the requested model-plan scope
- **WHEN** the proxy selects an account
- **THEN** no alternate account is selected
- **AND** the request fails with a routing error

### Requirement: Drain routing dashboard settings
Dashboard settings SHALL expose `sequential_drain`, `reset_drain`, and `single_account` as valid routing strategies. When `single_account` is selected, the dashboard SHALL allow choosing the configured account id and the backend SHALL persist it as nullable `single_account_id`.

#### Scenario: Operator saves a single-account route
- **WHEN** an operator selects `single_account` and chooses an account
- **THEN** the settings API persists the selected account id
- **AND** subsequent settings responses include that id

### Requirement: Manual account routing policy

Each account SHALL have a persisted manual routing policy with one of `normal`, `burn_first`, or `preserve`. Missing or legacy values SHALL be treated as `normal`.

#### Scenario: expendable accounts are selected before normal accounts

- **GIVEN** at least one eligible account has routing policy `burn_first`
- **AND** at least one eligible account has routing policy `normal`
- **WHEN** the load balancer selects an account
- **THEN** it selects from the `burn_first` pool before considering `normal` accounts

#### Scenario: preserved accounts are fallback only

- **GIVEN** at least one eligible account has routing policy `normal`
- **AND** at least one eligible account has routing policy `preserve`
- **WHEN** the load balancer selects an account
- **THEN** it selects from the `normal` pool before considering `preserve` accounts

#### Scenario: routing policy does not bypass eligibility gates

- **GIVEN** a request is filtered by model plan or additional quota eligibility
- **WHEN** an account has routing policy `burn_first`
- **THEN** that account is still excluded if it fails the model plan or additional quota gate

### Requirement: Additional quota routing policy

Each known additional quota MAY have a routing policy of `inherit`, `normal`, `burn_first`, or `preserve`. `inherit` SHALL use the selected account's routing policy. The other values SHALL override account routing policy for requests gated by that additional quota.

For additional-quota-gated requests, account selection SHALL use fresh additional-quota usage windows for budget and reset comparison and SHALL NOT reject an account solely because its standard 5h or 7d quota is exhausted.

#### Scenario: additional quota inherits account policy

- **GIVEN** an additional quota has routing policy `inherit`
- **WHEN** the load balancer selects an account for that additional quota
- **THEN** it applies the account's own routing policy

#### Scenario: additional quota override takes precedence

- **GIVEN** an additional quota has routing policy `burn_first`
- **AND** an account with fresh available quota for that additional quota has standard Codex quota exhausted
- **WHEN** the load balancer selects an account for that additional quota
- **THEN** the account remains eligible and is treated as `burn_first` for that selection

### Requirement: Reset-window preference selection
When earlier-reset routing preference is enabled, the account selector SHALL
support choosing which quota window drives reset-time ordering. The supported
windows SHALL be `primary` and `secondary`. The default SHALL be `secondary` to
preserve existing behavior.

#### Scenario: Primary reset window is selected
- **GIVEN** two healthy eligible accounts with different primary reset times
- **AND** earlier-reset preference is enabled with reset window `primary`
- **WHEN** account selection evaluates otherwise comparable candidates
- **THEN** the account with the earlier primary reset is preferred

#### Scenario: Secondary reset window remains the default
- **GIVEN** earlier-reset preference is enabled without an explicit reset-window override
- **WHEN** account selection evaluates otherwise comparable candidates
- **THEN** the account selector uses secondary-window reset ordering

### Requirement: Reset-window preference propagation
All proxy account-selection surfaces SHALL pass the configured reset-window
preference into the canonical load balancer. This includes HTTP responses,
WebSocket responses, bridge requests, compact requests, transcription requests,
file-backed responses, Codex control requests, and sticky fallback selection.

#### Scenario: WebSocket selection uses the configured window
- **GIVEN** dashboard settings set the reset-window preference to `primary`
- **WHEN** a WebSocket response request selects an account
- **THEN** the load balancer receives `primary` as the reset-window preference

### Requirement: Foreground routing treats local usage snapshots as non-authoritative

Unless an enabled account usage-limit policy explicitly blocks the account, foreground proxy account selection MUST NOT reject an otherwise active account solely because local standard usage snapshots, synthetic planner costs, or inferred budget pressure report that the account has reached or exceeded 100 percent usage. Such local usage data MAY influence ranking, health/drain decisions, opportunistic burn policy, dashboards, and diagnostics, but it MUST NOT be reported as upstream rate limiting and MUST NOT produce `no_accounts` before an upstream attempt when no explicit local policy or local capacity guard is exhausted.

#### Scenario: Active account at local primary usage exhaustion is still selectable

- **GIVEN** an upstream account is persisted as active
- **AND** its account usage-limit policy is disabled
- **AND** its latest local primary usage snapshot reports 100 percent usage with a future reset
- **WHEN** foreground account selection evaluates the account
- **THEN** the account remains eligible for upstream routing
- **AND** the selection result does not report a local `Rate limit exceeded` or `no_accounts` failure

#### Scenario: Active account at local secondary usage exhaustion is still selectable

- **GIVEN** an upstream account is persisted as active
- **AND** its account usage-limit policy is disabled
- **AND** its latest local secondary usage snapshot reports 100 percent usage with a future reset
- **WHEN** foreground account selection evaluates the account
- **THEN** the account remains eligible for upstream routing
- **AND** the local secondary usage snapshot is not promoted into a persisted upstream quota-exceeded state before an upstream response proves quota exhaustion

#### Scenario: Advisory usage reset is not persisted as an account block

- **GIVEN** an upstream account is persisted as active
- **AND** its account usage-limit policy is disabled
- **AND** its latest local usage snapshot reports 100 percent usage with a future reset
- **WHEN** foreground account selection evaluates and persists selection state for the active account
- **THEN** the account-level blocking reset remains unset
- **AND** a later upstream rate-limit response without reset metadata is governed by upstream retry/backoff cooldown rather than the advisory usage reset

### Requirement: Upstream rate and quota penalties are account-scoped by default

When upstream returns rate-limit or quota-exhaustion evidence for a selected account, the proxy MUST apply that penalty to the selected upstream account identity. The proxy MUST NOT invent model-scoped, transport-scoped, or request-kind-scoped upstream cooldown semantics unless upstream documentation or captured upstream response metadata proves that narrower upstream scope.

Upstream `rate_limit_exceeded` and `usage_limit_reached` responses MUST retain the account's rate-limit classification and persisted reset deadline. Early recovery from usage evidence MUST require available quota, not freshness alone: the primary sample MUST report less than 100% usage, or its reset MUST have elapsed with a newer available long-window sample. An applicable exhausted long-window sample MUST NOT clear the rate-limit hold. Peer replicas without runtime evidence of the current block MUST continue to honor the persisted deadline. These recovery rules MUST NOT change pre-visible failover eligibility or the upstream error code surfaced to the client.

After the quota debounce expires, a fresh applicable long-window sample at 100% MUST preserve an explicit quota-exhausted state when no usable credit override exists. When that exhausted sample supplies its reset time, routing MUST use that observed long-window reset instead of an earlier fallback deadline.

The evidence gate MUST apply only to usage-based recovery of rate-limit and explicit quota-exhaustion states, not unrelated account-health penalties. Ordinary `rate_limit_exceeded` cooldown and persisted-deadline expiry during foreground selection MUST remain unchanged and MUST NOT require a new quota sample. Monthly usage unsupported by the account's plan MUST NOT block recovery based on an available post-block primary sample.

When a fresh applicable exhausted sample omits reset metadata, an elapsed fallback deadline MUST NOT reactivate the account. An exhausted sample MUST be recent and, when a block marker exists, unambiguously post-block before replacing or removing that block's reset deadline. Credit overrides of an explicit quota block MUST use credit evidence recorded strictly after the block; cached pre-block credit availability MUST NOT clear the persisted quota status or block markers on any replica. Evidence recorded in the same integer Unix second as the persisted block MUST NOT count as post-block evidence. An expired long-window row MUST NOT veto recovery based on an available post-block primary sample or itself serve as fresh availability evidence.

#### Scenario: Upstream 429 marks only the selected account

- **GIVEN** account A is selected for a request
- **AND** upstream returns a rate-limit response for that request
- **WHEN** the proxy records the penalty
- **THEN** it marks account A as rate-limited or cooling down
- **AND** it does not create model-scoped or transport-scoped upstream cooldown buckets without upstream evidence

#### Scenario: Usage exhaustion preserves rate-limit deadlines

- **GIVEN** account A is selected while another account remains usable
- **AND** upstream returns `usage_limit_reached` for account A
- **WHEN** the proxy records the penalty
- **THEN** it marks account A rate-limited and preserves pre-visible failover
- **AND** fresh usage that still reports an exhausted primary or applicable long window does not clear the persisted deadline on either the marking replica or a peer
- **AND** any surfaced failure preserves the upstream error code

#### Scenario: Available usage permits early recovery on the marking replica

- **GIVEN** an upstream rate-limit hold with a future reset deadline and elapsed local cooldown
- **WHEN** a post-block primary sample reports less than 100% usage and no applicable long-window sample reports exhaustion
- **THEN** the marking replica can recover the account through the existing persisted state transition
- **AND** peer replicas observe the recovered state

#### Scenario: Unsupported monthly usage does not veto background recovery

- **GIVEN** an account whose plan has no monthly quota and whose persisted rate-limit deadline has elapsed
- **AND** storage contains an exhausted monthly row and an available post-block primary row
- **WHEN** background recovery evaluates the account
- **THEN** it ignores the unsupported monthly row and permits recovery from the primary evidence

#### Scenario: Ordinary rate-limit cooldown expires without usage refresh

- **GIVEN** an account blocked by `rate_limit_exceeded` with a persisted reset deadline
- **WHEN** foreground selection runs after that deadline without new usage data
- **THEN** the existing cooldown-expiry path can recover the account without requiring quota evidence

#### Scenario: Fresh exhausted long-window usage does not recover quota state

- **GIVEN** account A was explicitly marked quota-exceeded by an upstream quota rejection
- **AND** its quota debounce has expired
- **WHEN** refreshed usage still reports 100% consumption in the applicable long window with no usable credit override
- **THEN** account A remains quota-exceeded and unavailable for ordinary routing
- **AND** the observed long-window reset replaces any shorter fallback reset deadline

#### Scenario: Exhausted usage without reset metadata preserves the block

- **GIVEN** an explicitly quota-exhausted account has an elapsed fallback deadline
- **WHEN** its applicable long-window usage remains at 100% without reset metadata
- **THEN** foreground selection keeps the account unavailable
- **AND** later post-block usage proving available quota can recover the account

#### Scenario: Cached credits cannot override a new quota failure

- **GIVEN** cached usage reports usable credits before an upstream quota rejection
- **WHEN** another replica selects accounts after the rejection is persisted
- **THEN** the rejected account remains quota-exceeded and retains its block marker
- **AND** only credit evidence recorded after that block can override quota exhaustion

#### Scenario: Fractional pre-block credits cannot clear a persisted quota block

- **GIVEN** a credit snapshot was recorded before a rejection within the same Unix second
- **WHEN** the rejection is persisted with integer-second precision and either replica evaluates recovery
- **THEN** the snapshot does not qualify as post-block evidence
- **AND** a new credit snapshot in a later second can recover the account

#### Scenario: Expired exhaustion does not veto available primary evidence

- **GIVEN** a marking replica has an elapsed local cooldown and a future persisted rate-limit deadline
- **AND** a fresh post-block primary sample reports available quota while a stored exhausted long-window row has expired
- **WHEN** the replica evaluates early recovery
- **THEN** it ignores the expired long-window row and recovers from the primary evidence

#### Scenario: Historical exhaustion cannot rewrite a newer quota deadline

- **GIVEN** an explicit quota rejection has a persisted fallback deadline
- **AND** the latest exhausted long-window row is stale or not unambiguously post-block
- **WHEN** routing evaluates the account
- **THEN** that row does not replace or remove the persisted fallback deadline

### Requirement: Upstream rejections of the request payload are account neutral

Payload-wide rejections that would reproduce identically on every account MUST leave account health unchanged. The proxy MUST decide membership from the classified message, not the `invalid_request_error` code alone, and require HTTP 400 when a status is known. Exact `model_not_found` is model-scoped when it reaches health classification, regardless of status. Code-less legacy entitlement messages remain status-scoped; generic HTTP 5xx normalization to `server_error` keeps existing health handling. Neutrality MUST be logged and MUST NOT change failure classification, failover, or client status/body.

#### Scenario: Missing-tool-output rejection leaves account health untouched

- **GIVEN** account A is selected for input with a tool call missing its matching tool output
- **WHEN** upstream returns HTTP 400 `invalid_request_error` with a missing-tool-output message
- **THEN** account A receives no transient error, rate-limit, quota, or permanent-failure update
- **AND** the original non-retryable error is surfaced unchanged

#### Scenario: Repeated client payload rejection cannot starve unrelated sessions

- **GIVEN** one client repeatedly re-sends the same payload rejected for missing tool output
- **WHEN** those requests are served by accounts shared with other sessions
- **THEN** no serving account enters error backoff because of that payload
- **AND** a session hard-pinned to one of those accounts is not failed with a saturated-hard-affinity selection error caused by that payload

#### Scenario: Model-entitlement rejection leaves account health untouched

- **GIVEN** account A is selected for a model it is not entitled to use
- **WHEN** upstream returns the legacy message with no upstream code or type and HTTP 400 (locally normalized to `upstream_error` or `invalid_request_error`), or a statusless stream frame
- **THEN** account A receives no health penalty
- **AND** the skip is logged

#### Scenario: Model-entitlement rejection still fails over

- **GIVEN** account A returned the model-entitlement rejection for the requested model
- **WHEN** the proxy classifies that failure
- **THEN** the classification and failover decision remain unchanged, so an account with a different entitlement is still attempted
- **AND** status and body returned when every attempt is exhausted remain unchanged

#### Scenario: A model no source can serve cannot poison subscription accounts

- **GIVEN** a model resolves to no enabled source and therefore reaches subscription account selection
- **WHEN** a client polls repeatedly and every subscription account returns the legacy entitlement rejection
- **THEN** no serving account enters error backoff because of those rejections
- **AND** unrelated traffic hard-pinned to those accounts is not denied with a continuity-owner-unavailable or no-available-accounts selection error caused by them

#### Scenario: Exact model_not_found code is health-neutral

- **GIVEN** account A is selected
- **WHEN** health classification receives exact code `model_not_found` with a non-400 status
- **THEN** account A receives no transient error, rate-limit, quota, or permanent-failure update

#### Scenario: Model-entitlement rejection still penalizes the account

- **GIVEN** account A is selected and no exact `model_not_found` code is present
- **WHEN** upstream returns a non-400 failure with the legacy entitlement message
- **THEN** account A's existing health penalty remains in effect; only HTTP 400 qualifies for legacy message-based neutrality

#### Scenario: A genuine upstream failure still penalizes the account

- **GIVEN** account A is selected
- **WHEN** upstream returns `upstream_error` with a different message
- **THEN** account A receives the existing health penalty

### Requirement: Compact model rejection failover preserves payload ownership

Compact `model_not_found` failover MUST require the serialized compact body to pass the account-neutral replay check. Non-neutral compact requests MUST stay on the selected account; the rejection remains health-neutral.

#### Scenario: Non-neutral compact request stays on its account

- **GIVEN** a compact payload contains an account-bound reasoning item
- **WHEN** the selected account returns `model_not_found` and another account is eligible
- **THEN** the request is not sent to another account
- **AND** the original model rejection is returned without an account-health penalty

#### Scenario: Neutral compact request may use another entitlement

- **GIVEN** a compact payload passes the account-neutral replay check
- **WHEN** the selected account returns `model_not_found` before output and another account is eligible
- **THEN** bounded failover may select that account without penalizing the rejected account


### Requirement: Stale in-memory account sessions must not stay routable

The service MUST remove accounts from routing when they are paused, deleted,
marked `reauth_required`, or otherwise made unavailable by a permanent
credential/session failure. This applies even when a long-lived in-memory HTTP
bridge session still holds an older `ACTIVE` account object. When the account
is successfully imported, re-authenticated, or reactivated, the service MUST
clear the in-memory unavailable marker. The routing-unavailable state MUST be
derived from persisted account status and MUST converge on every replica
within the cache-invalidation bus bound (marks and clears both propagate);
bridge-session reuse checks MUST NOT add per-request database reads; sessions
pinned to a deleted account MUST NOT be reused on any replica. A local
unavailable mark set while a snapshot refresh is in flight MUST survive that
refresh: a refresh MUST NOT clear marks it could not have observed as committed
status when its database read started.

#### Scenario: Stale bridge session is not reused after account becomes unavailable

- **GIVEN** an HTTP bridge session was created while account A was active
- **AND** account A is later marked unavailable for routing
- **WHEN** a subsequent bridge request looks for a reusable session
- **THEN** the stale session for account A is not reused

#### Scenario: Re-authentication clears routing-unavailable state

- **GIVEN** account A was marked unavailable after a credential/session failure,
  including on a replica other than the one handling the re-authentication
- **WHEN** account A is re-authenticated successfully
- **THEN** account A is eligible for routing again subject to normal account
  selection gates on every replica after the invalidation bus converges,
  without requiring a process restart

#### Scenario: Pause on one replica stops bridge-session reuse on peers

- **GIVEN** replica B holds a warm HTTP bridge session pinned to account A whose in-memory snapshot reads `ACTIVE`
- **WHEN** account A is paused via a request served by replica A
- **THEN** after the invalidation bus converges, replica B refuses to reuse the warm bridge session for account A

#### Scenario: Local mark set during an in-flight snapshot refresh is preserved

- **GIVEN** a routing snapshot refresh is in flight and its database read observed
  account A as `ACTIVE` before a permanent failure was committed
- **WHEN** account A is marked routing-unavailable locally before that refresh
  finishes
- **THEN** the completed refresh MUST NOT drop the local mark based on its stale
  snapshot, and account A remains routing-unavailable on that replica until a
  later refresh observes a committed routable status

#### Scenario: Deletion on one replica stops bridge-session reuse on peers

- **GIVEN** replica B holds a warm HTTP bridge session pinned to account A whose in-memory snapshot reads `ACTIVE`
- **WHEN** account A is deleted via a request served by replica A
- **THEN** after the invalidation bus converges, replica B treats account A as routing-unavailable even though its in-memory account object still reads `ACTIVE`

### Requirement: Upstream rate-limit cooldown honors the Retry-After hint duration

The account cooldown SHALL last for the full duration expressed by a "try
again in" hint on an upstream rate-limit error. The parser SHALL
recognize hour, minute, second, and millisecond units, including their word
forms, and SHALL sum compound hints such as `1h2m3s` into a single duration.
A unit token SHALL be recognized only when it is not immediately followed by
another letter, so an unsupported longer word whose prefix matches a unit (for
example `month`, where `m` prefixes the word) is not mis-read as that shorter
unit. When the hint contains no recognizable unit token, the system SHALL fall
back to the error-count backoff schedule. A rate-limited account SHALL NOT be
re-selected before its cooldown elapses.

Explicit upstream reset metadata SHALL be accepted only when it resolves to a
finite deadline strictly later than the current time and no more than
`RATE_LIMIT_RESET_MAX_HORIZON_SECONDS` (366 days) in the future. `resets_at`
SHALL be interpreted as an absolute Unix timestamp and `resets_in_seconds`
SHALL be interpreted as a relative duration. When `resets_at` is invalid but
`resets_in_seconds` is valid, the relative duration SHALL be used. An accepted
fractional deadline SHALL be rounded up to the next whole second before
persistence. A persisted integer deadline produced by that rounding MAY be
less than one second beyond the raw 366-day horizon and MUST remain valid when
selection reconstructs it. When neither field is valid, the error SHALL be
treated as carrying no explicit reset metadata.

When the upstream rate-limit error carries no valid explicit reset metadata,
the resolved cooldown deadline SHALL be persisted on the account row
(`reset_at`) so the cooldown survives process restarts and is visible to all
replicas sharing the database: a parsed Retry-After hint deadline SHALL be
persisted rounded up to the next whole second (persistence stores `reset_at`
as an integer, so a short or fractional hint MUST NOT truncate down to an
already-elapsed deadline), and when the cooldown comes from the error-count
backoff fallback the persisted deadline SHALL be at least
`RATE_LIMITED_MIN_COOLDOWN_SECONDS` (30 seconds) in the future. The marking
replica's in-process cooldown MAY remain shorter than the persisted deadline
so its existing fresh-usage recovery gate is unchanged.

An already-persisted `rate_limited` reset deadline beyond the same plausibility
horizon SHALL be treated as missing metadata rather than as an unexpired
cooldown. A row carrying `blocked_at` SHALL still honor the existing 30-second
minimum floor and SHALL require recent usage evidence recorded after that block
before selection-time recovery may clear it. A row without `blocked_at` SHALL
require recent available usage evidence. In both cases, every applicable
derived quota window MUST report below `100%` usage before recovery.

#### Scenario: Compound minute-and-second hint sets the full cooldown

- **GIVEN** an upstream 429 whose message says "try again in 6m0s"
- **WHEN** the balancer records the rate limit for the account
- **THEN** the account cooldown lasts 360 seconds
- **AND** the account is not re-selected until its cooldown elapses

#### Scenario: Minutes-only hint is honored

- **GIVEN** an upstream 429 whose message says "try again in 20m"
- **WHEN** the balancer records the rate limit for the account
- **THEN** the account cooldown lasts 1200 seconds

#### Scenario: Unparseable hint falls back to backoff

- **GIVEN** an upstream 429 whose message has no recognizable "try again in" duration
- **WHEN** the balancer records the rate limit for the account
- **THEN** the cooldown uses the error-count backoff schedule instead

#### Scenario: Unsupported longer word is not mis-read as a shorter unit

- **GIVEN** an upstream 429 whose message says "try again in 1 month"
- **WHEN** the balancer records the rate limit for the account
- **THEN** the `month` token is not read as a 1-minute hint
- **AND** the cooldown uses the error-count backoff schedule instead

#### Scenario: Cooldown without upstream reset metadata is persisted

- **GIVEN** an upstream 429 that carries no `resets_at`/`resets_in_seconds` metadata and no parseable Retry-After hint
- **WHEN** the balancer records the rate limit for the account
- **THEN** the persisted account row holds status `RATE_LIMITED` with `blocked_at` set
- **AND** the persisted `reset_at` is at least 30 seconds in the future

#### Scenario: Retry-After hint deadline is persisted

- **GIVEN** an upstream 429 whose message says "try again in 20m" and that carries no reset metadata
- **WHEN** the balancer records the rate limit for the account
- **THEN** the persisted `reset_at` is approximately 1200 seconds in the future

#### Scenario: Short fractional Retry-After hint is not truncated away

- **GIVEN** an upstream 429 whose message says "try again in 500ms" and that carries no reset metadata
- **WHEN** the balancer records the rate limit for the account
- **THEN** the persisted integer `reset_at` deadline is strictly in the future
- **AND** peer replicas honor the hinted cooldown instead of reselecting the account immediately

#### Scenario: Plausible explicit reset metadata remains authoritative

- **GIVEN** an OpenAI service 429 carrying a finite `resets_at` deadline 30 days in the future
- **WHEN** the balancer records the rate limit for the account
- **THEN** the accepted explicit deadline is persisted
- **AND** the Retry-After/backoff fallback does not replace it

#### Scenario: Implausible explicit reset metadata uses the bounded fallback

- **GIVEN** an OpenAI service 429 carrying `resets_at=15023672358` while the current Unix time is approximately `1784146959`
- **AND** the error carries no valid `resets_in_seconds` or parseable duration
- **WHEN** the balancer records the rate limit for the account
- **THEN** the implausible absolute deadline is rejected
- **AND** the persisted deadline uses the minimum bounded backoff instead

#### Scenario: Valid relative metadata survives an invalid absolute value

- **GIVEN** an OpenAI service 429 whose `resets_at` is implausibly far in the future
- **AND** whose `resets_in_seconds` is a finite positive duration within 366 days
- **WHEN** the balancer records the rate limit for the account
- **THEN** the relative duration determines the persisted deadline

#### Scenario: Horizon-edge rounding remains stable

- **GIVEN** valid absolute or relative reset metadata resolves exactly 366 days after a fractional current timestamp
- **WHEN** the balancer rounds and persists the deadline to a whole second
- **THEN** persisted-state reconstruction continues to accept that deadline
- **AND** does not clear the cooldown solely because rounding crossed the raw horizon by less than one second

#### Scenario: Existing implausible deadline does not pin selection indefinitely

- **GIVEN** a persisted `rate_limited` account whose `reset_at` is more than 366 days in the future
- **AND** whose `blocked_at` minimum floor has elapsed
- **WHEN** selection reconstructs the account from fresh available usage evidence
- **THEN** the implausible deadline is treated as missing metadata
- **AND** normal compare-and-set recovery may restore the account to `active`

#### Scenario: Exhausted long-window quota prevents poisoned-row recovery

- **GIVEN** a persisted `rate_limited` account whose reset deadline is implausible
- **AND** a fresh primary window reports available quota
- **AND** an applicable weekly or monthly window reports `100%` usage
- **WHEN** selection reconstructs the account
- **THEN** the account remains `rate_limited`

#### Scenario: Implausible legacy deadline without a block marker recovers

- **GIVEN** a persisted `rate_limited` account whose reset deadline is implausible
- **AND** the row has no `blocked_at` marker
- **WHEN** selection reconstructs the account from recent available usage in every applicable window
- **THEN** normal compare-and-set recovery may restore the account to `active`

### Requirement: Selection state expires elapsed usage windows

When building account selection state, the proxy SHALL treat any main-window usage sample (primary or secondary) whose `reset_at` timestamp has elapsed as a reset window: the derived used percentage becomes `0.0` and the derived reset timestamp is cleared, regardless of the sample's recorded used percentage. The rule SHALL apply after weekly-only primary remapping and SHALL mutate only derived selection inputs, not stored usage rows. Expired samples SHALL map to `0.0` rather than unknown so usage-derived status recovery still evaluates.

#### Scenario: Stale sub-100% primary sample stops gating selection

- **GIVEN** upstream stopped reporting a primary window for an account
- **AND** the account's last stored primary row reports 87% used with an elapsed `reset_at`
- **WHEN** selection state is built for that account
- **THEN** the derived primary usage is `0.0` with no reset timestamp
- **AND** the sample no longer holds the account in the soft-drain tier or above sticky budget-safety thresholds

#### Scenario: Expired sample still allows blocked-status recovery

- **GIVEN** an account persisted as `rate_limited` whose usage sample has an elapsed `reset_at`
- **WHEN** selection state is built for that account
- **THEN** the expired sample evaluates as `0.0` used rather than unknown
- **AND** usage-derived status recovery can still return the account to `active`

#### Scenario: Weekly-only remap happens before expiry

- **GIVEN** an account whose payload reports only a weekly window in the primary slot
- **WHEN** selection state is built
- **THEN** the weekly-primary remap into the secondary slot is evaluated on the raw samples
- **AND** the elapsed-reset expiry applies to the remapped derived values

### Requirement: Rate-limit cooldowns are enforced across replicas

A replica that did not observe the upstream 429 MUST NOT transition a `RATE_LIMITED` account to `ACTIVE` while the persisted `reset_at` deadline is in the future unless background usage refresh proves that the exact blocked Free monthly window reset under the strict exception below. For `RATE_LIMITED` rows with `blocked_at` set but no persisted `reset_at` (legacy rows written before cooldown persistence), replicas MUST hold the account `RATE_LIMITED` until at least `blocked_at + RATE_LIMITED_MIN_COOLDOWN_SECONDS`. Recovery transitions MUST be written through the compare-and-set status update (`update_status_if_current`) so a stale snapshot cannot clobber a newer marking.

The reset-confirmed exception SHALL apply only to a Free account with a still-future persisted deadline after the 30-second minimum floor has elapsed. Post-block monthly history MUST contain a baseline whose reset deadline matches the persisted account deadline within five seconds, and an adjacent monthly before/after pair at or after that baseline MUST prove a real temporal reset. Both the after sample and latest monthly sample MUST be post-block and below `100%`. The recovery compare-and-set MUST match the persisted status, deactivation reason, `reset_at`, and `blocked_at`, then clear both markers when it writes `ACTIVE`. The evidence MAY be loaded from persisted history after a process restart, but availability alone and comparisons between non-neighboring rows MUST NOT satisfy the exception.

This constraint applies to every recovery path that writes account status, including the usage-refresh reconcile path. A usage refresh that observes available quota for a `RATE_LIMITED` account with `blocked_at` set MUST NOT rewrite the account to `ACTIVE` or clear its markers while the effective persisted cooldown is running unless the strict reset-confirmed exception succeeds. The replica that observed the current 429 MAY still recover earlier through its runtime-cooldown-gated fresh-usage path only when its runtime block marker is at least as recent as the effective persisted `blocked_at`; leftover runtime state from an earlier 429 MUST NOT unlock early recovery of a newer block. `RATE_LIMITED` rows without `blocked_at` keep the existing fresh-usage recovery. Generic 429 and Retry-After cooldowns without matching reset evidence, reset timestamp jitter, exhausted post-reset windows, and non-Free account exhaustion MUST remain protected until their ordinary recovery condition is met.

#### Scenario: Usage refresh does not clear a running Retry-After cooldown

- **GIVEN** an account marked `RATE_LIMITED` by a 429 whose Retry-After hint persisted `reset_at` 20 minutes in the future and `blocked_at` set
- **WHEN** a periodic usage refresh fetches fresh usage showing available quota before that deadline
- **AND** no qualifying Free monthly reset transition matches the persisted deadline
- **THEN** the persisted row keeps status `RATE_LIMITED` with its `reset_at` and `blocked_at` intact
- **AND** once the deadline elapses, a later refresh may recover the account to `ACTIVE` through the compare-and-set path

#### Scenario: Confirmed blocked Free monthly reset permits peer recovery

- **GIVEN** replica A marked a Free account `RATE_LIMITED` with `blocked_at` and a persisted deadline matching that account's monthly window
- **AND** the 30-second minimum floor has elapsed
- **WHEN** replica B observes a real post-block transition from the matching monthly baseline into a new available monthly window
- **AND** the latest monthly sample remains below `100%`
- **THEN** replica B may compare-and-set the account to `ACTIVE` before the old persisted deadline
- **AND** a successful transition clears `reset_at` and `blocked_at`

#### Scenario: Generic 429 without matching reset evidence remains protected

- **GIVEN** an account has a future persisted cooldown from an upstream 429 or Retry-After hint
- **AND** fresh usage reports availability but no temporal monthly reset whose baseline matches that deadline
- **WHEN** any replica evaluates recovery
- **THEN** the account remains `RATE_LIMITED` until an ordinary recovery condition is met

#### Scenario: Peer replica does not flip a cooling account back

- **GIVEN** balancer instance A marked account X `RATE_LIMITED` from a 429 with no reset metadata
- **AND** account X's recorded usage is below 100%
- **WHEN** a second balancer instance sharing the same database runs account selection
- **THEN** account X is not selected
- **AND** the persisted row remains `RATE_LIMITED` with its `reset_at` deadline intact until the deadline elapses or strict reset-confirmed recovery succeeds

#### Scenario: Stale runtime cooldown does not unlock early recovery of a newer block

- **GIVEN** a replica holds expired runtime cooldown state left over from an earlier 429 of account X
- **AND** account X was since re-marked `RATE_LIMITED` by a peer replica with a newer `blocked_at` and a future persisted `reset_at`
- **WHEN** the replica evaluates account X with usage recorded after the newer `blocked_at`
- **AND** no strict reset-confirmed transition matches the newer block
- **THEN** account X stays `RATE_LIMITED` and is not selected until the persisted deadline elapses

#### Scenario: Concurrent newer block wins the recovery race

- **GIVEN** reset evidence qualifies a blocked Free account for early recovery
- **AND** another replica changes its status or either block marker before recovery commits
- **WHEN** the recovery compare-and-set evaluates the older snapshot
- **THEN** it does not overwrite the newer account row
- **AND** the account is not made routable from the stale evidence

#### Scenario: Exhausted Plus primary window remains protected

- **GIVEN** a Plus account is `RATE_LIMITED` with primary usage at `100%`
- **WHEN** a replica observes available long-window usage or a long-window reset
- **THEN** the Free monthly reset exception does not apply
- **AND** the account remains unavailable until its ordinary recovery condition is met

#### Scenario: Legacy row without reset_at is floored

- **GIVEN** a persisted `RATE_LIMITED` row with `blocked_at` five seconds ago and `reset_at` NULL
- **WHEN** a fresh balancer instance evaluates it during selection
- **THEN** the account stays `RATE_LIMITED` and is not selected
- **AND** once the 30-second floor has elapsed, recovery back to `ACTIVE` is permitted through the compare-and-set path

### Requirement: Transient balancer health signals are replica-local

Transient error counts, error-backoff windows, drain/probe health tiers, probe success streaks, and in-flight/lease pressure SHALL be maintained per replica
as advisory routing state and SHALL NOT require cross-replica agreement;
persisted account status, `reset_at`, and `blocked_at` transitions are the
only cross-replica health signals. Each replica SHALL converge on its own
observations.

#### Scenario: Peer may route to an account draining elsewhere

- **GIVEN** replica A has drained account X after locally observed transient errors
- **WHEN** replica B, which has recorded no errors for X, performs selection
- **THEN** replica B may select account X
- **AND** replica B backs off independently once its own error threshold for X is reached

### Requirement: Round-robin tie-breaking is decorrelated across replicas

The `round_robin` routing strategy SHALL order candidate accounts primarily by
planner cost and then by least-recently-selected time, and SHALL break any
remaining exact tie using a per-replica salt mixed into the account identifier
through a keyed hash. The salt SHALL be stable for the lifetime of a replica
process (not randomized per selection), SHALL default to the replica's HTTP
responses-session bridge instance identity, and SHALL fall back to the host
identity when no bridge instance identity is configured. Mixing the salt SHALL
change only the final tie-break: the planner-cost and least-recently-selected
ordering SHALL remain identical to selection without a salt, so only genuinely
tied candidates are reordered.

#### Scenario: Replicas with distinct salts spread an exact tie

- **GIVEN** two or more healthy eligible accounts that are exactly tied on
  planner cost and least-recently-selected time
- **AND** two replicas configured with distinct per-replica salts
- **WHEN** each replica selects with the `round_robin` strategy
- **THEN** the replicas MAY break the tie toward different accounts so load
  spreads across the equally-good candidates instead of herding onto one

#### Scenario: Primary ordering is unaffected by the salt

- **GIVEN** candidate accounts that differ in planner cost or
  least-recently-selected time
- **WHEN** account selection uses the `round_robin` strategy under any salt
- **THEN** the account with the lower planner cost, or when costs are equal the
  least-recently-selected account, is selected regardless of the salt value

#### Scenario: Single-replica selection is deterministic

- **GIVEN** a fixed set of candidate accounts and a fixed per-replica salt
- **WHEN** the `round_robin` strategy selects repeatedly with unchanged state
- **THEN** the same account is selected every time

### Requirement: Probing accounts receive bounded recovery admission

For routing strategies that use the health-tier candidate pool, the load balancer MUST give replica-local `PROBING` accounts bounded opportunities to receive recovery traffic while healthy accounts remain. A probing account MUST become due when it has never been selected or at least the fixed probe quiet interval has elapsed since its last selection. When one or more probing accounts are due, selection MUST admit only the oldest-due probing account, using account id as a stable tie-break, ahead of the healthy pool for that selection. An unbound sticky selection or a sticky selection that can fall back from its existing owner MUST reserve that admission in replica-local runtime state before releasing the runtime lock for sticky repository work, so concurrent requests cannot consume the same due interval. The reservation MUST retain both its timestamp token and the runtime version captured at reservation. It MUST remain provisional through selection-time sticky repository work, the final local lease check, and selection-state persistence, and MUST be committed only if both captured values remain current when selection returns the probing account. If either value becomes stale, selection MUST release the reservation and retry without returning the stale probe. Sticky delete or upsert decisions made during selection MUST remain provisional through hard-sticky cap classification, final lease admission, selection-state persistence, and the probe reservation commit when applicable. Every other outcome MUST release the reservation without consuming the interval. Provisional reserve/release operations MUST NOT advance the runtime health-observation version used to reject stale Force Probe settlement; a committed recovery admission MUST advance it. When no probing account is due, healthy-first ordering MUST remain unchanged.

Recovery admission MUST occur only after all ordinary account eligibility, cooldown, model, security, quota, and local account-cap gates, but before budget and `burn_first`/`normal`/`preserve` preference shortcuts that could otherwise mask the due account. A hard-sticky owner MAY remain in the candidate set despite its local account cap solely to preserve fail-closed ownership, but every wider fallback candidate MUST pass the cap gate. When every otherwise available fallback is cap-filtered, an unavailable but under-cap fallback MUST NOT suppress the stable local account-cap error or be selected through transient-backoff fallback. Non-cap availability before and after cap filtering MUST be evaluated over each complete fallback pool so cross-account opportunistic eligibility is preserved, and an established local cap error MUST NOT be replaced by the opportunistic burn-window error. Returning a local cap error MUST preserve the existing hard-sticky owner mapping without deleting or rebinding it. Recovery admission MUST NOT displace a selectable existing sticky owner merely to probe another account, and it MUST NOT change the behavior of routing strategies that intentionally bypass health-tier pool ordering.

#### Scenario: Due probing account progresses while a healthy account exists

- **GIVEN** one eligible healthy account and one eligible probing account whose last selection is older than the fixed probe quiet interval
- **WHEN** an unbound health-tier-aware selection occurs
- **THEN** the probing account is selected for one recovery attempt
- **AND** its selection timestamp prevents another bounded recovery admission until the quiet interval elapses again

#### Scenario: Recent probing account does not displace healthy routing

- **GIVEN** one eligible healthy account and one eligible probing account selected less than the fixed probe quiet interval ago
- **WHEN** health-tier-aware selection occurs
- **THEN** the healthy account is selected

#### Scenario: Routing policy cannot starve a due probe

- **GIVEN** an eligible probing account is due while a healthy `burn_first` or non-preserved account remains
- **WHEN** health-tier-aware selection applies routing-policy preferences
- **THEN** the due probing account receives the bounded recovery admission before those preferences

#### Scenario: Oldest due probing account rotates fairly

- **GIVEN** multiple eligible probing accounts are due while healthy accounts remain
- **WHEN** health-tier-aware selection occurs
- **THEN** only the probing account with the oldest selection timestamp is admitted
- **AND** account id deterministically breaks an exact timestamp tie

#### Scenario: Existing sticky owner is retained

- **GIVEN** a request has a selectable sticky owner on a healthy account
- **AND** another account is due for probing recovery
- **WHEN** sticky selection occurs
- **THEN** the existing owner remains selected
- **AND** the sticky mapping is not rebound for recovery sampling

#### Scenario: Concurrent unbound stickies share one recovery admission

- **GIVEN** a probing account is due while a healthy account remains
- **AND** multiple requests concurrently observe distinct sticky keys with no existing owner
- **WHEN** those requests perform sticky selection
- **THEN** at most one request selects the due probing account for that quiet interval
- **AND** the other requests observe the reservation and retain healthy-first routing

#### Scenario: Concurrent sticky fallbacks share one recovery admission

- **GIVEN** a probing account is due while a healthy account remains
- **AND** multiple sticky requests have existing owners that are temporarily unavailable
- **WHEN** those requests concurrently select from the wider fallback pool
- **THEN** at most one request selects the due probing account for that quiet interval
- **AND** the other fallback requests observe the reservation and retain healthy-first routing

#### Scenario: Lease race releases a provisional probe admission

- **GIVEN** a sticky request reserves a due probing account while it performs sticky persistence
- **AND** another request fills that account's local concurrency cap before the final lease check
- **WHEN** the reserving request rejects the probing account and selects or reports another outcome
- **THEN** the probing account's prior selection timestamp is restored
- **AND** the quiet interval is not consumed by traffic that was never admitted

#### Scenario: Released reservation does not invalidate Force Probe settlement

- **GIVEN** an accepted Force Probe is loading usage for a probing account
- **AND** a concurrent sticky request reserves and then releases that probing account without selecting it
- **WHEN** the Force Probe settles against otherwise unchanged runtime health
- **THEN** its success is not rejected as stale because of the provisional reservation
- **AND** reserve/release does not advance the runtime health-observation version

#### Scenario: Newer health observation invalidates a sticky probe reservation

- **GIVEN** a sticky request reserves a due probing account and begins sticky repository work
- **AND** a newer runtime health observation advances that account's version and changes its health tier before admission commits
- **WHEN** the stale sticky selection attempts to return the reserved probing account
- **THEN** selection releases the reservation and retries against the newer runtime state
- **AND** it does not return the stale probe or persist sticky affinity to it

#### Scenario: Saturated probing account is excluded from sticky fallback

- **GIVEN** a hard-sticky owner is temporarily unavailable
- **AND** a due probing fallback account is at its local concurrency cap
- **AND** an eligible healthy fallback remains below its cap
- **WHEN** sticky fallback selection occurs
- **THEN** the saturated probing account is excluded from the fallback pool
- **AND** the healthy account is selected without rebinding the sticky mapping to the saturated account

#### Scenario: Saturated-only sticky fallback reports local cap pressure

- **GIVEN** a hard-sticky owner is temporarily unavailable
- **AND** every wider fallback account is at its local concurrency cap
- **WHEN** sticky fallback selection cannot retain the owner
- **THEN** selection returns the stable local account-cap error
- **AND** it does not report global upstream unavailability or delete or rebind the sticky mapping

#### Scenario: Unavailable under-cap fallback does not mask cap pressure

- **GIVEN** a hard-sticky owner is temporarily unavailable
- **AND** every otherwise available wider fallback is at its local concurrency cap
- **AND** another wider fallback is under cap but unavailable because of quota, rate limit, cooldown, or account status
- **WHEN** sticky fallback selection cannot retain the owner
- **THEN** selection returns the stable local account-cap error
- **AND** the unavailable under-cap fallback does not cause global upstream-unavailability classification

#### Scenario: Opportunistic fallback cap pressure is classified over the complete pool

- **GIVEN** a hard-sticky owner is temporarily unavailable
- **AND** multiple wider fallbacks are opportunistically eligible when evaluated together
- **AND** every such fallback is at its local concurrency cap
- **WHEN** opportunistic sticky fallback selection cannot retain the owner
- **THEN** selection returns the stable local account-cap error
- **AND** it does not replace that reason with the opportunistic burn-window error

#### Scenario: Backoff-only fallback does not bypass local cap pressure

- **GIVEN** a hard-sticky owner is temporarily unavailable
- **AND** every normally usable wider fallback is at its local concurrency cap
- **AND** another under-cap fallback is still in transient error backoff
- **WHEN** sticky fallback selection evaluates the post-cap pool
- **THEN** it returns the stable local account-cap error
- **AND** it does not select or bind the backoff-only fallback

#### Scenario: Cap classification discards a provisional sticky deletion

- **GIVEN** an unavailable hard-sticky owner would otherwise be reallocated because of budget pressure
- **AND** every normally usable wider fallback is at its local concurrency cap
- **WHEN** selection finalizes the stable local account-cap error
- **THEN** any provisional delete or rebind decision is discarded
- **AND** the existing hard-sticky owner mapping remains unchanged

### Requirement: Trusted cyber intent narrows the existing account pool

Account routing MUST constrain an authenticated direct Responses WebSocket
turn requiring `trusted_cyber` by passing
`require_security_work_authorized=True` to the canonical selector before the
first upstream attempt and every later retry. The selector MUST apply the
constraint only to accounts already permitted by API-key, account, model,
service-tier, ownership, health, quota, affinity, concurrency, and failover
rules. Routing MUST NOT add an account, change the configured strategy, rebind
an owner, or fall back to an ordinary account.

#### Scenario: First attempt uses the capable pool
- **WHEN** an authenticated direct WebSocket turn establishes `trusted_cyber`
- **THEN** its first account-selection call requires a
  security-work-authorized account
- **AND** no ordinary account receives an upstream attempt

#### Scenario: Empty capable pool fails closed
- **WHEN** a required turn has no eligible security-work-authorized account
- **THEN** selection returns the existing typed
  `no_security_work_authorized_accounts` error
- **AND** its advisory states that no ordinary-account fallback occurred
- **AND** an earlier reactive or account/model error cannot replace that typed
  capability-routing result
- **AND** ordinary routing is not attempted

#### Scenario: Ordinary routing is unchanged
- **WHEN** an authenticated direct WebSocket turn has neither a trusted signal
  nor required lineage
- **THEN** selection receives the same scope, strategy, ownership, admission,
  and retry inputs as before this change

### Requirement: Accounts have a reversible usage-limit policy

Each account SHALL support an optional default maximum used percentage, optional 5-hour and weekly override percentages, and one enabled flag. Each percentage MUST be greater than 0 and at most 100, and the API MUST reject other values. The policy SHALL default to disabled for new and existing accounts. In an update, an omitted percentage MUST keep its stored value, null MUST clear it, and a number MUST replace it. An enabled update MUST leave at least one stored percentage; otherwise it MUST be rejected without changing the stored policy. Disabling SHALL keep the saved percentages, and removal SHALL clear all of them and disable the policy. The API MUST commit the policy and invalidate local selection inputs before it acknowledges the update.

#### Scenario: Operator disables and re-enables a saved policy

- **GIVEN** an account has an enabled maximum usage of 10 percent
- **WHEN** the operator disables the policy and later re-enables it by sending only the enabled flag
- **THEN** routing ignores the policy while it is disabled
- **AND** the saved 10 percent applies again once it is re-enabled

#### Scenario: Stale dashboard toggles without reverting newer values

- **GIVEN** a dashboard loaded a maximum of 10 percent
- **AND** another client changed the stored maximum to 20 percent
- **WHEN** the stale dashboard toggles the policy by sending only the enabled flag
- **THEN** the stored maximum remains 20 percent

#### Scenario: Re-enabling a removed policy fails

- **GIVEN** a dashboard cached a disabled policy that another client has since removed
- **WHEN** the stale dashboard enables the policy
- **THEN** the request is rejected
- **AND** no cached percentage is restored

### Requirement: Usage-limit thresholds apply per normalized window

After weekly-only and monthly-only account shapes are normalized, an override SHALL replace the default only for the window whose duration matches it: 300 minutes for the 5-hour override and 10080 minutes for the weekly override. Monthly and other windows SHALL use only the default. A window without an override SHALL inherit the default, and a window with neither SHALL be unrestricted. A window SHALL reach its limit when its current used percentage is greater than or equal to its effective threshold. When historical monthly and normalized weekly-only shapes coexist, observations from fetches further apart than the shared sibling-fetch margin MUST be ordered by `recorded_at`; closer observations MUST use quota metadata and reset-deadline precedence, and the weekly-primary shape MUST win an exact tie.

#### Scenario: Unequal window thresholds

- **GIVEN** a default of 80, a 5-hour override of 70, and a weekly override of 90
- **WHEN** current 5-hour usage is 65 percent and weekly usage is 75 percent
- **THEN** the account remains available

#### Scenario: Equality reaches the limit

- **GIVEN** an enabled maximum usage of 10 percent
- **WHEN** the current weekly observation is exactly 10 percent used
- **THEN** the policy state is `reached`

#### Scenario: Weekly override does not govern monthly usage

- **WHEN** only a weekly override is enabled on a monthly-only account
- **THEN** monthly usage remains unrestricted

#### Scenario: Fresh weekly shape supersedes elapsed monthly telemetry

- **GIVEN** a monthly-capable account has an old elapsed monthly observation
- **AND** a later weekly-only primary observation reports usage below the maximum
- **WHEN** the policy is evaluated
- **THEN** it uses the weekly observation and the policy state is `available`

### Requirement: Enabled usage limits fail closed without current data

An enabled policy MUST evaluate to `data_unavailable` when a window with an effective threshold has no current observation, only a stale observation, or no used percentage. Elapsed window rows MUST NOT count as exhaustion evidence. Windows without an effective threshold MUST NOT block the policy, and an unknown-duration placeholder alone MUST NOT establish an unrestricted account shape. An enabled override MUST require a current matching observation unless the plan has known zero capacity for that window or the account has a normalized monthly-only shape.

For an account whose policy is enabled when the poll returns, a successful usage poll without standard windows MUST supersede older standard observations in every applicable slot, including a weekly window stored in the primary slot, a reported window without a used percentage MUST supersede the older observation in its slot, and selection inputs MUST be invalidated. An account without an enabled policy MUST keep its stored observations and its disabled-policy routing behavior. Once standard telemetry commits for an enabled policy, cancellation of a later read in the same refresh MUST NOT skip selection invalidation, and a cancelled policy read MUST invalidate conservatively before cancellation propagates.

#### Scenario: Missing observations block the account

- **GIVEN** an account has an enabled policy and no current standard observation
- **WHEN** the selector evaluates the account
- **THEN** the account is not selected and its state is `data_unavailable`

#### Scenario: Override has no current matching observation

- **GIVEN** an enabled 5-hour override on a plan with positive or unknown 5-hour capacity
- **WHEN** the 5-hour observation is absent or its reset has elapsed, while the weekly observation is fresh
- **THEN** the policy state is `data_unavailable`

#### Scenario: Capped account loses standard telemetry

- **GIVEN** an enabled policy has fresh standard observations below its threshold
- **WHEN** a successful poll returns no standard windows
- **THEN** the dashboard reports `data_unavailable`
- **AND** selection rejects the account with `account_usage_limit_reached`

#### Scenario: Post-commit policy read is cancelled

- **GIVEN** a below-limit observation is cached for an enabled policy
- **WHEN** a blocking observation commits and the following policy read is cancelled
- **THEN** local selection inputs are invalidated before cancellation propagates
- **AND** no new work is authorized from the old observation

### Requirement: Enabled usage limits gate account selection

An account whose enabled policy is `reached` or `data_unavailable` MUST be excluded after upstream status, quota, and cooldown checks and before error-backoff classification, sticky affinity, single-account routing, manual routing policy, additional-quota routing, health-tier selection, backoff fallback, fair-share capacity accounting, and every routing strategy. Additional-quota routing MUST NOT bypass the standard policy. Excluded accounts MUST contribute no fair-share stream capacity or lease and key counters. A policy block MUST NOT change the account's persisted upstream status.

When every otherwise eligible candidate is excluded by its policy, including a hard-sticky owner whose peers form a congested pool, selection MUST return `account_usage_limit_reached` with HTTP 429, type `rate_limit_error`, and no upstream reset deadline. It MUST NOT report an upstream rate limit or a fair-share denial, even when other accounts are upstream rate-limited or quota-exceeded. Opportunistic admission MUST NOT rewrite the code to `rate_limit_exceeded`, and the all-blocked path MUST honor caller inputs that disable pool-exhaustion errors or widen the exhaustion-evidence pool. An account that is itself upstream exhausted MUST keep the public `usage_limit_reached` error and its reset metadata. Direct HTTP Responses requests, streaming and nonstreaming, and backend SSE terminal events MUST use the same code and type.

#### Scenario: Another account is selected below the limit

- **GIVEN** account A has reached its maximum usage
- **AND** account B is otherwise eligible and below its maximum
- **WHEN** the proxy selects an account
- **THEN** it selects account B and no fallback selects account A

#### Scenario: Additional quota does not bypass the policy

- **GIVEN** account A has additional quota for the requested model and has reached its standard maximum usage
- **WHEN** gated-model routing ignores standard upstream quota status
- **THEN** account A remains excluded

#### Scenario: Reset usage makes the account eligible again

- **GIVEN** an account was excluded because a window reached its maximum
- **WHEN** a post-reset observation reports every limited window below its threshold
- **THEN** the account becomes eligible without any policy change

#### Scenario: Mixed pools report the local policy error

- **GIVEN** one otherwise eligible account is `reached` or `data_unavailable`
- **AND** another account is upstream rate-limited and therefore not a candidate
- **WHEN** no account can be selected
- **THEN** selection returns `account_usage_limit_reached`

#### Scenario: Hard-sticky owner policy precedes peer fair share

- **GIVEN** a hard-sticky owner is `reached` and the other eligible accounts are congested for the API key
- **WHEN** the proxy re-evaluates the owner
- **THEN** selection returns `account_usage_limit_reached` without waiting for peer capacity
- **AND** the sticky mapping is unchanged

#### Scenario: Upstream exhaustion keeps its public error

- **GIVEN** an account is upstream quota-exceeded with reset metadata and its local policy is also reached
- **WHEN** no account can be selected
- **THEN** the public error remains `usage_limit_reached` with HTTP 429 and the upstream reset metadata

#### Scenario: HTTP Responses request is denied by policy

- **WHEN** a streaming or nonstreaming HTTP Responses request is denied solely by an enabled policy
- **THEN** it returns HTTP 429 with code `account_usage_limit_reached` and type `rate_limit_error`
- **AND** nothing is dispatched upstream

### Requirement: Disabled policies preserve routing-pool semantics

When every policy is disabled, the usage-policy and concurrency-cap projections MUST preserve canonical routing, backoff fallback, and terminal-error semantics. Administratively unavailable and policy-blocked accounts MUST NOT contribute fair-share capacity or become selectable, and the evidence needed for canonical fallback and terminal errors MUST remain available independently of those projections. Opportunistic admission MUST keep its cap-before-upstream-exhaustion error precedence for accounts that no policy blocks, and cap exhaustion MUST NOT mask a policy denial.

#### Scenario: Backoff owner with an excluded peer

- **GIVEN** an active account in error backoff is below its concurrency cap
- **AND** its only peer is paused, or is excluded by public account loading, and every policy is disabled
- **WHEN** the pool is projected for usage policy and concurrency admission
- **THEN** the established backoff fallback behaves as before the feature
- **AND** the peer contributes no fair-share capacity

#### Scenario: Upstream quota evidence is retained

- **GIVEN** a backoff owner has a rate-limited or quota-exceeded peer in the loaded pool
- **WHEN** ordinary or soft-sticky routing evaluates the pool with every policy disabled
- **THEN** the established backoff fallback remains available

### Requirement: Shared transports authorize every new turn

Each new logical HTTP bridge turn, synthetic bridge prewarm, and `response.create` on an existing proxy WebSocket MUST re-evaluate the pinned account's policy before dispatch, including when a bridge keeps or reacquires its stream lease. The final check MUST run after the waits for serialized dispatch, durable continuity preparation, and, on a WebSocket, response-create lease acquisition. A WebSocket MUST also check before lease acquisition so that concurrency exhaustion cannot hide a policy denial. Authorization reads MUST NOT hold the bridge pending-response lock, and each read MUST have a five-second deadline.

A blocking policy MUST reject only the unsent work with `account_usage_limit_reached` and release its queue, waiter, lease, reservation, and gate accounting. Already-dispatched work MUST keep its ownership and settlement. A bridge MUST retire after its admitted turns drain; a WebSocket MUST keep its shared upstream. A failed or timed-out read MUST reject the new work with HTTP 503 `account_usage_limit_authorization_failed` without retiring the transport, and its request log MUST NOT record an upstream status code.

A missing, paused, or deactivated owner, or a `reauth_required` owner whose stored access token is known to be expired, MUST fail the new turn as owner-unavailable (`previous_response_owner_unavailable` on a WebSocket, the bridge continuity-lost response on a bridge) without creating a new lease. A `reauth_required` owner whose token is not known to be expired MUST be evaluated like an active owner. After the final check, a pending upstream reconnect MUST transfer the unsent frame through the existing reconnect path. The sender MUST atomically confirm that it still owns an unexpired pending frame before binding its owner or sending it; it MUST NOT dispatch or settle again a frame the reader already finalized, and MUST release any lease acquired for that frame. A rejected frame MUST keep ownership of its cleanup until settlement completes, and cancellation MUST propagate without abandoning that cleanup.

#### Scenario: Reused bridge owner reaches its limit

- **GIVEN** an HTTP bridge is pinned to an account from an earlier turn
- **AND** the account's policy becomes `reached` or `data_unavailable`
- **WHEN** a new turn reuses the bridge with a retained or released stream lease
- **THEN** the turn fails with `account_usage_limit_reached` before upstream dispatch
- **AND** earlier turns settle normally and the bridge retires after they drain

#### Scenario: Policy changes while a bridge turn waits for dispatch

- **GIVEN** a bridge turn passed queue and response-create admission
- **WHEN** its account becomes usage-limited during the serialized-dispatch wait or durable continuity preparation
- **THEN** the turn fails with `account_usage_limit_reached` without being sent
- **AND** its queue, waiter, and lease accounting are released

#### Scenario: WebSocket policy read fails

- **GIVEN** a proxy WebSocket has an admitted response in flight
- **WHEN** the policy read for a new `response.create` fails or times out
- **THEN** only the new frame fails with `account_usage_limit_authorization_failed` and is not sent
- **AND** the admitted response completes on the same upstream

#### Scenario: Pinned owner becomes unavailable

- **GIVEN** a proxy WebSocket is pinned to an account that is then deleted, paused, deactivated, or `reauth_required` with a known-expired token
- **WHEN** the client sends a new `response.create`
- **THEN** it fails with `previous_response_owner_unavailable` before upstream dispatch
- **AND** admitted work on the socket continues

#### Scenario: Reauthentication warning keeps policy routing

- **GIVEN** a pinned owner becomes `reauth_required` with a token that is not known to be expired
- **WHEN** a new bridge turn or `response.create` is authorized
- **THEN** an `available` policy permits the same owner and a `reached` policy blocks the turn

#### Scenario: Cancellation interrupts rejected-frame cleanup

- **WHEN** a final check rejects an admitted WebSocket frame and cancellation arrives while its account lease is being released
- **THEN** nothing is sent upstream and the frame's lease, reservation, and gate are released
- **AND** overlapping dispatched work keeps its own settlement

### Requirement: Final selection authorization fails closed

Final owner authorization MUST read committed policy, status, and standard telemetry in one database snapshot, independently of the selection cache. It MUST distinguish permission, a policy block, an unavailable owner, and an authorization failure, and it MUST NOT report an unavailable owner as policy-blocked. Peer replicas MUST keep the existing invalidation and TTL fallback; acknowledging a mutation MUST NOT be assumed to invalidate every replica synchronously.

If selection inputs are invalidated during affinity persistence or recovery-probe commitment, selection MUST NOT return the account from that attempt or keep its provisional lease; it MUST retry against fresh inputs within a bounded budget, and a fresh evaluation that finds an owner or policy denial MUST return that error. If they are invalidated during process-seed persistence, selection MUST release its provisional admission and fail closed with `selection_state_changed` before upstream dispatch. If the budget runs out because inputs keep changing, sticky and unbound selection MUST fail closed with the retryable local 503 `selection_state_changed`, even when the owner check would allow the account. Every failed final authorization MUST release provisional leases, token pressure, and recovery probes, MUST NOT publish a new or changed sticky owner, and MUST keep already committed affinity and process-seed owners. A rejected probe admission MUST NOT consume the recovery quiet interval. Cancellation MUST propagate only after this cleanup finishes, including when cancellation repeats during cleanup.

#### Scenario: Usage crosses a threshold while affinity is persisted

- **GIVEN** an account was selected from an available observation
- **WHEN** a committed observation crosses its threshold and invalidates selection inputs during affinity persistence
- **THEN** that attempt's provisional lease and concurrency accounting are released
- **AND** the retried evaluation returns `account_usage_limit_reached` without an account
- **AND** the committed affinity is unchanged

#### Scenario: Selection inputs keep changing through retry exhaustion

- **WHEN** selection inputs change after every bounded selection attempt
- **THEN** selection fails closed with `selection_state_changed` and publishes no new affinity
- **AND** provisional leases and recovery probes are released

#### Scenario: Owner disappears on the final attempt

- **WHEN** the selected owner is deleted or becomes administratively unavailable during the final attempt
- **THEN** selection returns no account or lease and publishes no new sticky owner
- **AND** the error reports owner unavailability rather than a policy block

#### Scenario: Policy changes while probe commitment waits

- **GIVEN** an account has an enabled 20 percent maximum and a fresh 10 percent observation
- **WHEN** the maximum becomes 10 percent and selection inputs are invalidated while recovery-probe commitment waits
- **THEN** the account is not dispatched and its provisional admission is released
- **AND** the rejected attempt does not consume the probe quiet interval

#### Scenario: Policy changes during process-seed persistence

- **WHEN** a required owner's policy becomes blocking and selection inputs are invalidated while the first process seed is persisted
- **THEN** the request fails with `selection_state_changed` before upstream dispatch and its provisional admission is released
- **AND** the committed process seed keeps its owner

#### Scenario: Existing owner on a replica with cached selection inputs

- **GIVEN** the replica's selection cache still holds a disabled policy
- **AND** a blocking policy has committed in the shared database
- **WHEN** the replica authorizes the next dispatch for an existing owner
- **THEN** the authorization read denies the dispatch according to the committed policy

### Requirement: Synthetic warmups respect account usage limits

Every synthetic warmup surface MUST apply the standard usage-limit evaluator before dispatch, and warmup modes and manual force controls MUST NOT bypass it. Reset-confirmed and staggered limit-warmup planning MUST evaluate the refreshed standard observations before creating an attempt. The streaming limit-warmup sender MUST freshly load the account and its current standard observations and evaluate them again immediately before sending. A `reached` or `data_unavailable` result MUST fail the attempt with `account_usage_limit_reached`, and a failed final read MUST fail it with `account_usage_limit_authorization_failed`; neither MAY send the probe. Disabled and `available` policies MUST keep existing warmup behavior. Warmup authorization MUST NOT write the policy or status it read back during claim, request-log, or usage settlement, so a policy acknowledged after that read remains intact. Quota-planner warmup dispatch MUST reuse its resolved dashboard settings snapshot without another settings wait after final owner authorization.

#### Scenario: Secondary usage reaches the limit before a reset-confirmed probe

- **GIVEN** a primary-window reset creates a limit-warmup candidate
- **AND** current secondary usage is at or above the account's enabled maximum
- **WHEN** planning or final sender authorization evaluates the account
- **THEN** no synthetic request is sent
- **AND** an attempt created before the final check fails with `account_usage_limit_reached`

#### Scenario: Operator edits the policy before warmup settlement

- **GIVEN** a warmup authorized against a 20 percent maximum
- **WHEN** the operator saves a 30 percent maximum before the warmup settles
- **THEN** settlement keeps the 30 percent policy

### Requirement: Unavailable telemetry is not a numeric analytics sample

Historical usage calculations MUST drop unavailable measurement placeholders before window functions, deltas, averages, or trends use their values. A genuine zero-percent measurement with valid quota metadata MUST remain a measurement.

#### Scenario: Placeholder between real measurements

- **GIVEN** a window has measurements of 70 and 71 percent with an unavailable placeholder between them
- **WHEN** demand is calculated
- **THEN** the positive usage delta is one percentage point, not 71

### Requirement: Missing short-window telemetry cannot authorize early recovery

When an upstream rate-limit hold has a future deadline, a confirmed long-window reset MUST NOT clear the hold while the latest primary row is an unavailable placeholder and the plan's primary capacity is positive or unknown; known zero primary capacity MUST ignore that placeholder. The latest row of the reset window MUST be a real measurement, so a newer placeholder MUST NOT confirm availability. A real zero-percent measurement with valid quota metadata MUST remain available evidence.

#### Scenario: Long-window reset with a missing short-window measurement

- **GIVEN** a rate-limited paid account has a future deadline tied to its long window
- **AND** the long window has a confirmed reset while the latest primary row is a placeholder
- **WHEN** background recovery evaluates the account
- **THEN** it keeps the hold until valid short-window evidence or the deadline permits recovery

### Requirement: Dashboard shows usage-limit state and reserved quota

Account summaries SHALL expose the saved percentages, the enabled flag, each window's effective threshold, and the evaluated state (`disabled`, `available`, `reached`, or `data_unavailable`). Account cards, lists, and summary counts SHALL show an otherwise active account in state `reached` as `Limit reached` and in state `data_unavailable` as `Usage unavailable`, SHALL show a non-active upstream status instead, and the account list status filter SHALL use the same displayed status. Quota bars SHALL show the reserved share as a hatched segment on the left, usable quota next, and consumed quota on the right, with an accessible label; the reserved share SHALL NOT exceed provider remaining. A percentage beside such a bar SHALL keep the provider-remaining number and take its severity color from usable quota. Usage donuts SHALL show reserved credits as one hatched slice, separate from usable and consumed credits.

After an acknowledged policy mutation, the dashboard SHALL apply the acknowledged policy to every cached account list and SHALL show an enabled policy as `Usage unavailable` until a read returns the evaluated state. A read that started before the mutation, including one whose query has since become inactive, MUST NOT revert the acknowledged policy, and overlapping mutations MUST apply in order.

#### Scenario: Reached policy is distinct from upstream exhaustion

- **GIVEN** an active account has reached its enabled maximum
- **WHEN** it is shown on an account card or list
- **THEN** it displays `Limit reached`, not an upstream quota status

#### Scenario: Upstream status takes precedence

- **GIVEN** an account has reached its enabled maximum and its upstream status is quota exceeded
- **WHEN** it is shown on an account card
- **THEN** it displays `Quota exceeded`

#### Scenario: Remaining quota with a reserve

- **WHEN** usage is 54 percent and the effective threshold is 80 percent
- **THEN** the view shows 46 percent provider remaining, 20 percent reserved, and 26 percent usable

#### Scenario: Refetch fails after a policy change

- **GIVEN** an operator enables or edits a policy and the API acknowledges it
- **WHEN** the following account-list refetch fails
- **THEN** the dashboard shows the acknowledged policy as `Usage unavailable`
- **AND** it does not keep a stale off or `Active` state

#### Scenario: Inactive read settles after a save

- **GIVEN** an account read starts before a policy mutation and its query then becomes inactive
- **WHEN** the mutation is acknowledged and the older read settles
- **THEN** the cached policy still reflects the acknowledged mutation

### Requirement: Reserve-oriented editing
The editor SHALL ask how much quota to keep for direct use, converting reserve percentages to the existing maximum-used API contract. Zero reserve SHALL map to 100 percent maximum-used; the input's declared maximum MUST exclude 100 percent reserve because the API requires a positive maximum-used value. The editor SHALL show one row per reported 5-hour or weekly window, holding the reserve that applies to that window: its override, otherwise the default. It SHALL add one row for the default when window telemetry is unknown or no standard window is reported (labeled All windows, or Monthly for a monthly-only account), or when a monthly, nonstandard, or unidentified window is reported alongside a standard window (labeled Other windows). The editor MUST NOT offer a 5-hour or weekly row when that window is absent, and monthly usage MUST NOT use a weekly override.
Each row SHALL show provider remaining and the quota Codex LB could still use with the unsaved reserve, and SHALL mark a window as reached before saving when its remaining quota is at or below the reserve. A disabled policy SHALL show the full remaining quota as usable.
A blank row SHALL mean no reserve. On save, a standard row equal to the default it would inherit SHALL clear its override; any other value SHALL be stored as that window's override. When no default row is shown, the stored default MUST be retained. Hiding an inapplicable override MUST preserve its saved value when another row is edited. Saving with no reserve in every shown row SHALL remove the policy. Save and Cancel SHALL appear only while the draft differs from the saved policy, and Escape SHALL discard the draft; a saved policy with no reserve in any shown row SHALL instead offer removal without an edit. An edited reserve outside the range from 0 up to but excluding 100 percent SHALL show inline range feedback and SHALL prevent saving; validation SHALL apply only to edited rows so an untouched row keeps its exact saved value. The enable switch SHALL be visible in every state, SHALL be unavailable until a policy is saved, and SHALL apply immediately. Saving a new policy SHALL enable it. The editor SHALL label an enabled policy in state `reached` or `data_unavailable` with `Limit reached` or `Usage unavailable` and SHALL NOT show a separate active-state badge.
Bars SHALL place reserved quota on the left, usable quota next, and consumed quota on the right. Stripes SHALL not exceed provider remaining.

#### Scenario: Twenty percent reserve
- **WHEN** the operator saves a 20 percent reserve and usage is 54 percent
- **THEN** the maximum-used API value SHALL be 80
- **AND** the bar SHALL show 20 percent striped on the left, 26 percent usable next, and 54 percent consumed on the right.

#### Scenario: Unsaved reserve previews a blocked window
- **GIVEN** an enabled policy and a 5-hour window with 35 percent remaining
- **WHEN** the operator types a 40 percent 5-hour reserve without saving
- **THEN** the 5-hour row SHALL show 0 percent usable and mark the window as reached.

#### Scenario: Rows show effective reserves
- **GIVEN** a default of 80, a 5-hour override of 70, and a weekly override of 90 on an account reporting 5-hour and weekly windows
- **THEN** the editor SHALL show a 30 percent 5-hour reserve and a 10 percent weekly reserve and no default row
- **WHEN** the operator changes the weekly reserve to 15 and saves
- **THEN** the update SHALL set the 5-hour override to 70 and the weekly override to 85 without changing the default.

#### Scenario: Window matching the default keeps inheriting
- **GIVEN** a default of 80 and no overrides on an account reporting 5-hour and weekly windows
- **WHEN** the operator changes only the 5-hour reserve to 30 and saves
- **THEN** the update SHALL set the 5-hour override to 70 and clear the weekly override.

#### Scenario: Clearing every row removes the policy
- **WHEN** the operator clears every shown reserve of a saved policy and saves
- **THEN** the policy SHALL be removed and disabled.

#### Scenario: Policy left with only an unreported-window override
- **GIVEN** an enabled policy whose only value is a 5-hour override on an account that reports only a weekly window
- **THEN** the editor SHALL offer removal without an edit
- **AND** removing it SHALL clear every value and disable the policy.

#### Scenario: Reserve controls follow reported windows
- **GIVEN** an account reports only a weekly standard window
- **THEN** the editor SHALL offer only a weekly row, and saving it SHALL retain the stored default and any hidden 5-hour override.
- **GIVEN** an account reports only a monthly standard window
- **THEN** the editor SHALL offer a Monthly row backed by the default without 5-hour or weekly rows.
- **WHEN** the operator saves, disables, or re-enables that policy
- **THEN** the monthly effective limit SHALL retain the same default-policy semantics.

#### Scenario: Nonstandard windows do not offer standard overrides
- **WHEN** reported windows have durations other than 300 or 10080 minutes
- **THEN** the editor SHALL offer only an All windows row for the default
- **AND** a 10080-minute window in either reported slot SHALL offer a weekly row.

### Requirement: Invalid refresh tokens require account re-authentication

The system MUST classify an upstream OAuth `invalid_refresh_token` refresh
failure as permanent, persist the affected account as re-authentication required
through the guarded refresh-account status path, and exclude that account from
normal account selection until an operator reauthenticates or imports fresh
credentials.

#### Scenario: OAuth invalid-refresh-token response removes the account from routing

- **GIVEN** an active account attempts a token refresh
- **WHEN** upstream OAuth returns `invalid_refresh_token`
- **THEN** the refresh path persists the account status as `reauth_required`
- **AND** the account is not selected for subsequent routed requests until fresh
  credentials are supplied

### Requirement: Re-authentication-required accounts remain request-routable

The system MUST distinguish request routability from refresh-token eligibility. `active` accounts MUST be request-routable. A `reauth_required` account MUST remain request-routable only while its stored access token is not known to be expired; paused and deactivated accounts MUST remain excluded.

This status baseline is canonical for proxy selection, owner-bound affinity, warmup, automations, API-key account pools and scopes, probes, access-token-authenticated usage and reset-credit operations, and dashboard projections of routable capacity. Capability-specific references to active, eligible, or hard-unavailable accounts MUST apply this baseline unless a stricter credential-expiry, security, ownership, model, quota, cooldown, or operator-policy gate is explicitly required.

Selecting a routable `reauth_required` account MUST use its stored access token without proactive refresh-token exchange. Its sticky, bridge, file, response, and realtime ownership MUST remain bound while that token is unexpired. Once a known access-token expiry is reached, new proxy selection and live bridge reuse MUST stop before upstream I/O. Movable soft affinity MAY fail over, while hard account-owned continuity MUST remain fail-closed rather than crossing accounts.

A permanent forced-refresh failure while serving a movable request MUST release the account's lease and exclude it from that request's remaining attempts. The failure MUST NOT create a process-wide routing block before the stored access token's known expiry.

#### Scenario: Token-invalidated account remains in the pool

- **GIVEN** account A is `reauth_required` with a usable stored access token
- **WHEN** an ordinary proxy or supporting access-token operation selects an account
- **THEN** account A remains eligible after all other applicable gates
- **AND** its refresh token is not proactively exchanged

#### Scenario: Warning state preserves ownership

- **GIVEN** account A owns sticky or hard continuity
- **WHEN** account A becomes `reauth_required` with an unexpired stored access token
- **THEN** the ownership remains bound to account A
- **AND** the transition alone does not delete or rebind continuity

#### Scenario: Expired warning account is quiesced locally

- **GIVEN** account A is `reauth_required`
- **AND** its stored access token has reached its known expiry
- **WHEN** a new proxy request selects an account or considers bridge reuse
- **THEN** account A is rejected before upstream I/O
- **AND** hard account-owned continuity does not move to another account

#### Scenario: All expired warning accounts report reauthentication

- **GIVEN** every otherwise scoped account is `reauth_required` with a known-expired access token
- **AND** an additional-quota evidence gate would otherwise reject those accounts first
- **WHEN** account selection runs
- **THEN** selection fails with an explicit message that all accounts require reauthentication

#### Scenario: Current request excludes a rejected warning account

- **GIVEN** a movable request selected account A
- **AND** forced refresh fails permanently after upstream rejects A's access token
- **WHEN** the request retries selection
- **THEN** account A is excluded from that request's remaining attempts
- **AND** account A may still be considered by a later independent request

#### Scenario: Request-routable account can be selected for scoped routing

- **GIVEN** account A is `reauth_required`
- **WHEN** an operator opens a scoped account-routing picker
- **THEN** account A is offered as selectable

#### Scenario: Hard-blocked account cannot be newly selected for scoped routing

- **GIVEN** account A is paused or deactivated
- **WHEN** any routing strategy or account-scoped picker evaluates account A
- **THEN** account A is not selectable

#### Scenario: Re-authentication-required account cannot be paused into resumable state

- **GIVEN** account A is `reauth_required`
- **WHEN** an operator attempts to pause account A
- **THEN** the request is rejected
- **AND** account A remains `reauth_required`

### Requirement: Revoked-token stream rejection retires refresh-warning accounts safely

Checking repaired credentials after a `token_revoked` stream error MUST read account columns inside the open session. For unchanged `reauth_required` rows, the proxy MUST CAS-upgrade `deactivation_reason` to `token_revoked`, invalidate `_selection_inputs_cache` on win, fence local routing updates by per-account generation, and emit a routing bump even if an intervening state change suppresses the local mark.

#### Scenario: Detached session row with refresh warning upgrades to token_revoked

- **GIVEN** forced refresh set `reauth_required` with `refresh_token_invalidated` before a `401 token_revoked` stream error settled
- **AND** the repository session detaches the ORM instance upon exit
- **WHEN** `_clear_revoked_routing_block_if_repaired` evaluates the account with unchanged credentials
- **THEN** it reads the row inside the open session without raising `DetachedInstanceError`
- **AND** it CAS-upgrades `deactivation_reason` to `token_revoked`, marks the account routing-unavailable, and invalidates `_selection_inputs_cache`

#### Scenario: Concurrent credential repair is not blocked by stale token_revoked settlement

- **GIVEN** an account row is `reauth_required` with `refresh_token_invalidated` when `token_revoked` is handled
- **AND** a concurrent re-authentication wins the CAS or rotates the stored credentials
- **WHEN** `_clear_revoked_routing_block_if_repaired` finishes evaluating the row
- **THEN** it does not mark the account routing-unavailable
- **AND** an `active` row with rotated credentials clears any existing routing block

### Requirement: Overload rejections deprioritize the account for fresh selection

When upstream rejects a fresh admission for an account as overloaded
(`server_is_overloaded` or `overloaded_error`), the proxy MUST record the
rejection, at the point where account health is written for it, in a
replica-local per-account window that is independent of the transient error
count and MUST NOT be reset by later successes on that account. When at least three rejections land inside a 120-second window, the
proxy MUST deprioritize the account for fresh (unbound) selection for a
bounded interval that grows exponentially with consecutive trips (60 seconds
base, capped at 600 seconds, decaying to the base after 30 minutes without a
trip); the level MUST saturate once the cap is reached so sustained overload
cannot grow it without bound, and a trip while already deprioritized MUST NOT
shorten the deadline.
Deprioritization MUST be soft: selection first runs over the candidates not in
overload backoff and, when the configured strategy and budget gates select
none of them, runs again over the full candidate pool exactly as before. It
MUST apply wherever a NEW account is chosen for a request — unbound selection
and the sticky path's fresh binding, reallocation, or fallback pick — and MUST
NOT apply to an established sticky owner, a continuity owner, or a
hard-affinity owner. The
proxy MUST log when the backoff engages. The failure classification, the
failover decision, the existing transient error penalty, and the status and
body returned to the client MUST remain unchanged.

#### Scenario: Warm sessions keep masking the generic error counters

- **GIVEN** account A is rejected as overloaded on fresh admissions while its
  bridge-reuse and sticky sessions keep succeeding
- **WHEN** three rejections arrive within 120 seconds
- **THEN** account A enters overload backoff even though its transient error
  count is zero
- **AND** fresh selection skips account A while another candidate is available

#### Scenario: Backoff never empties the pool

- **GIVEN** every selectable account is in overload backoff
- **WHEN** a fresh request selects an account
- **THEN** selection proceeds over the full candidate pool as if no account
  were backed off

#### Scenario: Backoff yields to an ineligible remainder

- **GIVEN** account A is in overload backoff and the configured strategy
  selects none of the other accounts (rate-limited, cooling down, in generic
  error backoff, or excluded by the strategy's budget gates)
- **WHEN** a fresh request selects an account
- **THEN** account A is selected rather than failing the request or reporting
  an account-cap error

#### Scenario: A previously unseen sticky key binds away from the backed-off account

- **GIVEN** account A is in overload backoff and account B is selectable
- **WHEN** a request carrying a session or prompt-cache key with no established
  owner selects an account
- **THEN** the new binding is made to account B
- **AND** a request whose key already maps to account A keeps using account A

#### Scenario: HTTP-status overload rejections keep their code

- **GIVEN** upstream answers a fresh admission with an HTTP 5xx whose body
  carries `server_is_overloaded`
- **WHEN** the same-account transient retries are exhausted and health is
  written after settlement
- **THEN** the health write carries `server_is_overloaded` rather than a
  collapsed `server_error`, so the rejection counts toward the account's
  overload window

#### Scenario: Recovery-probe reservation follows the selected pool

- **GIVEN** a fresh request whose selection ran over the overload-free
  candidates
- **WHEN** the selected account is a due recovery probe that needs a
  reservation
- **THEN** the reservation is taken from that same overload-free pool, so an
  older due probe skipped by the overload pass cannot invalidate the selection

#### Scenario: Pinned sessions are not denied by overload backoff

- **GIVEN** account A is in overload backoff
- **WHEN** a request hard-pinned to account A (continuity owner, sticky
  session, or file affinity) selects an account
- **THEN** the pin is honored exactly as before

#### Scenario: Consecutive trips back off longer, bounded

- **GIVEN** account A trips the window repeatedly with each burst starting when
  the previous backoff expires
- **WHEN** the backoff deadline is computed for each trip
- **THEN** the interval doubles from 60 seconds and never exceeds 600 seconds
- **AND** after 30 minutes without a trip the next trip returns to 60 seconds

#### Scenario: Non-overload transient errors do not feed the window

- **GIVEN** account A returns a transient `server_error`
- **WHEN** the proxy records account health
- **THEN** the generic transient error is recorded as before
- **AND** the overload window for account A is unchanged

### Requirement: Upstream overload rejections back off and then isolate the account

The balancer SHALL keep a replica-local sliding window of upstream overload admission rejections (`server_is_overloaded`, `overloaded_error`) per account that successes do not reset. When the window trips, the account SHALL enter a bounded, exponentially growing **soft backoff** during which fresh unbound selection and fresh sticky bindings prefer other candidates. When the backoff level reaches the isolation trip level, the account SHALL instead be **isolated** for the dashboard setting `proxy_overload_isolation_seconds` (default 1800; `0` disables isolation and keeps the soft backoff only; the environment variable `CODEX_LB_PROXY_OVERLOAD_ISOLATION_SECONDS` is the deprecated fallback the dashboard inherits while its value is unset). The window used for an isolation MUST be the one carried by the balancer's most recent request snapshot, never a settings read from the error funnel. While isolated, established soft sticky owners MAY be released as specified by `sticky-session-operations`. In both stages the account MUST be dropped from a candidate pool only while at least one other candidate remains, and the configured strategy MUST judge eligibility of the remaining pool: when it rejects every overload-free candidate, selection MUST fall back to the full pool exactly as before. The backoff level MUST NOT decay while the account is backed off or isolated; it decays only after a quiet interval measured from the later of the last trip and the backoff deadline. Hard continuity owners MUST NOT be moved by either stage. The balancer MUST emit a warning when isolation engages, naming the account, level and isolation interval.

#### Scenario: Sustained rejection escalates from soft backoff to isolation

- **GIVEN** an account whose overload window has tripped twice (soft backoff)
- **WHEN** it trips a third time
- **THEN** the account is isolated for the configured isolation interval instead of the next soft interval
- **AND** a warning `Account overload isolation engaged` is logged with the level and interval

#### Scenario: Isolation is disabled by a zero interval

- **GIVEN** the dashboard stores `proxy_overload_isolation_seconds = 0` (or the column is NULL and `CODEX_LB_PROXY_OVERLOAD_ISOLATION_SECONDS=0`)
- **WHEN** an account's overload window trips at or beyond the isolation level
- **THEN** it receives the capped soft backoff interval and is never marked isolated

#### Scenario: Dashboard value overrides startup environment

- **GIVEN** the process environment leaves the isolation window at 1800 seconds and `PUT /api/settings` stores `proxyOverloadIsolationSeconds: 240`
- **WHEN** a request has been served after the change and an account's overload window then trips at the isolation level
- **THEN** the account is isolated for 240 seconds without a restart

#### Scenario: Leaving isolation while still rejected re-isolates

- **GIVEN** an account whose isolation deadline just passed
- **WHEN** its overload window trips again within the decay interval
- **THEN** its level has not decayed and the account is isolated again

#### Scenario: A lone candidate is never held out

- **GIVEN** the only selectable account is isolated
- **WHEN** a request selects an account
- **THEN** the isolated account is selected rather than failing with `No available accounts`

### Requirement: Weighted strategies discount recent upstream error rate

The balancer SHALL keep a replica-local window (600 s) of upstream outcomes per account: successes recorded by `record_success` and the account-attributable transient failures recorded by `record_errors`. Rate-limit, quota, permanent and account-neutral failures MUST NOT be counted. When the dashboard setting `proxy_account_error_rate_weighting_enabled` is true (default; the environment variable `CODEX_LB_PROXY_ACCOUNT_ERROR_RATE_WEIGHTING_ENABLED` is the deprecated fallback the dashboard inherits while its value is unset) and the window holds at least 10 outcomes, the `capacity_weighted` and `relative_availability` strategies MUST multiply the candidate's draw weight by `max(0.05, 1 - error_rate)`; with fewer outcomes or the setting disabled the multiplier MUST be neutral. The switch MUST be read from the request's `RoutingTunables` snapshot when states are built, never from the process settings inside selection. The multiplier MUST NOT change `relative_availability` top-k membership or any deterministic probe pick, and deterministic strategies (`round_robin`, `usage_weighted`, `fill_first`, `sequential_drain`, `reset_drain`, `single_account`) MUST be unaffected. The discount MUST lift as the window clears without requiring a success.

#### Scenario: A flaky account receives proportionally less weighted traffic

- **GIVEN** two accounts with equal remaining credits under `capacity_weighted`
- **AND** one of them recorded 12 transient failures interleaved with 12 successes in the last ten minutes (so its `error_count` latch is zero)
- **WHEN** fresh selections are drawn
- **THEN** the flaky account is drawn about half as often as the clean one
- **AND** it is still drawn (the weight floor keeps sampling it)

#### Scenario: Thin evidence is neutral

- **GIVEN** an account with nine failures and no successes in the window
- **WHEN** its draw weight is computed
- **THEN** the multiplier is `1.0`

#### Scenario: Weighting can be disabled

- **GIVEN** the dashboard stores `proxy_account_error_rate_weighting_enabled = false` (or the column is NULL and `CODEX_LB_PROXY_ACCOUNT_ERROR_RATE_WEIGHTING_ENABLED=false`)
- **WHEN** an account has failed every request in the window
- **THEN** its draw weight multiplier is `1.0`

#### Scenario: Dashboard value overrides startup environment

- **GIVEN** the process environment sets `CODEX_LB_PROXY_ACCOUNT_ERROR_RATE_WEIGHTING_ENABLED=true` and the dashboard stores `false`
- **WHEN** states are built for a weighted selection
- **THEN** every candidate's multiplier is `1.0`

### Requirement: Resilience toggles follow the dashboard value

Soft drain (the draining/probing health tiers), the deterministic failover decision and the circuit-breaker selection gate MUST be controlled by the `dashboard_settings` columns `soft_drain_enabled`, `deterministic_failover_enabled` and `circuit_breaker_enabled`. A NULL column MUST inherit the process environment value (the deprecated `CODEX_LB_*` alias) and then the code default, and a non-NULL column MUST win over both; the effective value MUST come from the single `configuration-tiers` resolver, and the settings API MUST report each toggle's effective value and provenance. Account selection MUST resolve the three toggles once from the dashboard-settings snapshot its caller obtained before entering runtime locks — the same snapshot that produced the concurrency caps — MUST apply that resolution to every reload of its selection inputs (sticky and non-sticky retries, exclusion- and security-filtered pools) and to opportunistic admission, and MUST NOT read the database, await the settings cache or read `get_settings().<toggle>` for them while holding a runtime lock or inside the retry loop. Force Probe settlement MUST take one snapshot before acquiring the account lock. The background state builds — the quota planner tick, the quota planner forecast endpoint and the usage-refresh recovery reconciliation — MUST resolve soft drain from one dashboard-settings snapshot taken per tick or per request outside any runtime lock (the settings cache, or the dashboard-settings row the usage-refresh cycle already read) and pass it into the state build, so the health tier they compute follows the dashboard toggle; they MUST NOT resolve the environment layer while a snapshot is available. Only a caller with no snapshot at all (tests, tools) resolves the environment layer, which is the pre-dashboard behaviour. Changing a toggle in the dashboard MUST take effect on the next selection on every replica without a restart.

#### Scenario: Dashboard turns soft drain off

- **GIVEN** `CODEX_LB_SOFT_DRAIN_ENABLED` is unset (default on) and an operator sets soft drain off in the dashboard
- **WHEN** the next selection evaluates an account whose primary usage is above the fixed drain threshold
- **THEN** the account stays in the healthy tier instead of entering the draining tier
- **AND** no database read or settings-cache await happened under the runtime lock

#### Scenario: Background state builds follow the dashboard soft-drain value

- **GIVEN** `CODEX_LB_SOFT_DRAIN_ENABLED` is unset (default on) and the dashboard stores `soft_drain_enabled = false`
- **WHEN** the quota planner tick or forecast endpoint builds its account states, or the usage-refresh recovery evaluates a recoverable account
- **THEN** the states are built with soft drain off, so an account above the fixed drain threshold stays in the healthy tier
- **AND** the snapshot was taken once for that tick or request, outside any runtime lock

#### Scenario: Dashboard turns deterministic failover off

- **GIVEN** an operator has set deterministic failover off in the dashboard
- **WHEN** a stream, compact or WebSocket attempt fails before the first event with a failover-eligible classification
- **THEN** the proxy surfaces the failure instead of retrying on the next account

#### Scenario: Dashboard enables the circuit-breaker gate the environment left off

- **GIVEN** `CODEX_LB_CIRCUIT_BREAKER_ENABLED=false` and an operator turns the circuit breaker on in the dashboard
- **AND** every account's breaker is open
- **WHEN** a selection runs
- **THEN** the balancer reports the upstream as degraded because the breakers are open, without a restart

#### Scenario: Inherited toggle follows a later environment change

- **GIVEN** a toggle's dashboard column is NULL
- **WHEN** the process environment value changes and the process restarts
- **THEN** the new environment value applies and the settings API reports `source: "env"` (or `"default"` when it equals the code default)

### Requirement: Routing weights and overload isolation are dashboard settings

The in-flight pressure penalty (`proxy_account_inflight_penalty_pct`), the leased-token weight (`proxy_account_lease_token_weight`), the account lease TTL (`proxy_account_lease_ttl_seconds`), the overload isolation window (`proxy_overload_isolation_seconds`) and the error-rate weighting switch (`proxy_account_error_rate_weighting_enabled`) MUST be `dashboard_settings` columns of the same name, resolved as code default < environment < dashboard: a NULL column inherits the process environment value (or the code default), and a non-NULL column wins over the environment. The first-boot seed and the migration MUST leave the columns NULL. The settings API MUST expose each effective value with a `provenance` entry and accept the tri-state update (omitted = unchanged, `null` = inherit, value = store) with the bounds of the corresponding `Settings` field; the in-flight penalty MUST additionally be bounded at 100 on write (an inherited environment value above 100 MUST still be readable), and a dashboard lease TTL MUST satisfy the same `account-lease-ttl-covers-*` timeout invariants that startup validation applies to the environment value, evaluated against the effective request budgets. The load balancer MUST NOT read the process settings for these values on the request path: the proxy service MUST resolve them once per selection or lease operation from the cached dashboard snapshot it already holds for that operation (the snapshot the concurrency caps are derived from) and pass them into account selection, opportunistic admission and lease acquisition, and the balancer MUST thread that snapshot through every runtime-lock section of the operation without reading settings. A path that carries no request snapshot (the stream error funnel recording an overload rejection, an unkeyed bridge session reacquiring its lease) MUST reuse the balancer's most recent request snapshot rather than read settings; the environment applies only before the first request has been served. The background state builds (the quota planner tick and forecast endpoint, the usage-refresh recovery reconciliation) MUST resolve the knobs from the dashboard-settings snapshot they take once per tick or per request and pass them into the state build; only a caller with no snapshot at all (tests, tools) resolves the environment alone. A changed value takes effect within the settings cache TTL without a restart, with these runtime semantics: a new isolation window applies to trips recorded after the change only — an account already isolated keeps its existing deadline, and storing `0` does not lift an active isolation; a new lease TTL applies at the next stale-lease reclaim pass to every existing lease (judged by its acquisition time). The environment variables remain as deprecated fallbacks for one release and are removed in the next minor.

#### Scenario: Dashboard value overrides startup environment

- **GIVEN** the process environment sets `CODEX_LB_PROXY_ACCOUNT_INFLIGHT_PENALTY_PCT=2.5` and the dashboard stores `proxy_account_inflight_penalty_pct = 10`
- **WHEN** account states are built for a selection
- **THEN** each in-flight request adds 10 percentage points of pressure, not 2.5

#### Scenario: Background state builds resolve the knobs from the dashboard snapshot

- **GIVEN** the process environment leaves `proxy_account_inflight_penalty_pct` at 2.5 and the dashboard stores `proxy_account_inflight_penalty_pct = 37.5`
- **WHEN** the quota planner tick or forecast endpoint builds its account states, or the usage-refresh recovery evaluates a recoverable account
- **THEN** the state build receives the routing tunables resolved from the dashboard snapshot (in-flight penalty 37.5), not the environment value
- **AND** no settings read happens under a runtime lock

#### Scenario: Cleared dashboard value returns to the environment

- **GIVEN** the dashboard stores `proxy_account_lease_ttl_seconds = 1200` while the environment sets `CODEX_LB_PROXY_ACCOUNT_LEASE_TTL_SECONDS=1800`
- **WHEN** `PUT /api/settings` sends `proxyAccountLeaseTtlSeconds: null`
- **THEN** the response reports the effective TTL 1800 with `provenance.proxy_account_lease_ttl_seconds.source` `"env"`
- **AND** the next request snapshot judges stale leases against 1800 seconds

#### Scenario: Isolation window change applies to future trips only

- **GIVEN** an account isolated for 1800 seconds with 1000 seconds remaining
- **WHEN** the dashboard stores `proxy_overload_isolation_seconds = 0` (or 240)
- **THEN** the account stays isolated until its existing deadline
- **AND** the next account whose window trips at the isolation level receives the soft backoff only (or 240 seconds)

#### Scenario: Lease TTL change applies at the next reclaim pass

- **GIVEN** a response-create lease acquired 700 seconds ago while the effective lease TTL was 900
- **WHEN** the dashboard stores `proxy_account_lease_ttl_seconds = 600` and the next selection or lease acquisition runs its stale-lease reclaim
- **THEN** that lease is reclaimed as stale in that pass

#### Scenario: Selection never reads settings under the runtime lock

- **GIVEN** a request whose selection acquires the balancer's runtime lock
- **WHEN** the balancer builds states, reclaims stale leases and evaluates draw weights
- **THEN** every knob comes from the `RoutingTunables` snapshot passed in for that operation and no settings or database read happens inside the lock section

#### Scenario: Out-of-bounds value is rejected

- **WHEN** `PUT /api/settings` sends `proxyAccountInflightPenaltyPct: 150`, `proxyAccountLeaseTtlSeconds: 0`, or a lease TTL below the proxy or compact request budget (for example 120 with the default 600 s budget)
- **THEN** the request is rejected with a validation error naming the violated invariant and the stored values are unchanged

### Requirement: Code-less upstream HTTP 429 rejections enter a short replica-local burst cooldown

When upstream answers a stream dispatch for a selected account with HTTP 429 whose error body carries no error code or type (normalized to `upstream_error`, classified `retryable_transient`), the proxy MUST, at the point where account health is written for that failure, record a replica-local per-account **burst cooldown** on the account's runtime state in addition to the existing transient error penalty. The cooldown deadline MUST be `now + clamp(retry_after, 5 s, 30 s)`, where `retry_after` is the upstream `Retry-After` value and a missing value applies 5 s; a rejection that arrives while a cooldown is already active MUST extend the deadline and MUST NOT shorten it. While the cooldown is active the account MUST be treated exactly as an account in overload soft backoff wherever a NEW account is chosen for a request — fresh (unbound) selection and the sticky path's fresh binding, reallocation, or fallback pick: it MUST be dropped from a candidate pool only while at least one other candidate remains, and when the configured strategy and budget gates select none of the remaining candidates, selection MUST run again over the full pool exactly as before. The cooldown MUST NOT engage the overload isolation stage, MUST NOT feed the overload rejection window, MUST NOT move an established sticky owner, a continuity owner, or a hard-affinity owner, MUST NOT write `RuntimeState.cooldown_until`, the persisted account status, `reset_at`, or `blocked_at`, MUST NOT change the failure classification or the status and body returned to the client, and MUST NOT be exposed as a new setting. A 429 that carries a rate-limit or quota code (`rate_limit_exceeded`, `usage_limit_reached`) MUST keep the existing rate-limit handling and MUST NOT engage the burst cooldown. The proxy MUST log a warning when the cooldown engages, naming the account under the configured redaction policy, the applied cooldown seconds, and the upstream `Retry-After` value.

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

### Requirement: Usage-policy rejection retains cleanup ownership through partial failures

A rejected persistent-transport request MUST release its provisional admission and gate even when API-key reservation settlement fails. Failed settlement MUST retain an owner for a bounded-count cleanup retry. Websocket scope cleanup MUST keep its existing bounded wait even when rejection settlement stalls. Cancellation during bridge rejection MUST complete request cleanup, idle stream release, and required session retirement before propagating. Reader-owned requests and client error fields MUST retain their existing semantics.

#### Scenario: Websocket settlement fails once during rejection

- **WHEN** reservation release fails once after final usage-policy authorization rejects a websocket request
- **THEN** admission and gate ownership are released and reservation settlement remains eligible for cleanup retry

#### Scenario: Rejection settlement stalls during scope cancellation

- **WHEN** a rejected websocket request's initial settlement or cleanup retry stalls and the websocket scope is cancelled
- **THEN** unrelated pending-request and connection-lease cleanup proceeds after the existing bounded wait while the registered rejection task retains settlement ownership

#### Scenario: Anchored bridge rejection is cancelled during lease release

- **WHEN** an anchored continuation is rejected and cancellation arrives during create-lease release
- **THEN** stream ownership is released and required session retirement completes before cancellation propagates

### Requirement: Reserve presentation follows effective quota windows

Account summaries and reserve editors MUST expose the quota windows selected by policy evaluation, including fresh weekly-primary telemetry superseding older monthly telemetry. Dashboard primary quota constrained by a weekly reserve MUST classify the reserve-caused reduction as reserved, while provider-consumed quota remains consumed.

#### Scenario: Weekly usage supersedes old monthly telemetry

- **WHEN** fresh weekly-primary telemetry supersedes an old monthly row and reaches the weekly policy limit
- **THEN** the summary and editor expose the weekly usage and effective weekly threshold responsible for the block

#### Scenario: Weekly reserve constrains unused primary quota

- **WHEN** an unused Plus account has primary capacity 225, weekly capacity 7560, and a weekly maximum of 1 percent
- **THEN** the primary donut shows 75.6 usable credits, 149.4 reserved credits, and zero consumed credits

### Requirement: Sticky owner admission and retry metadata

Sticky selection MUST preserve upstream exhaustion reset metadata for a hard owner. A soft selection that allows cap spillover MUST exclude a capped account whose local cooldown expires between cap evaluation and the draw. A rejected recovery probe MUST release provisional admission and restore its still-current provisional affinity even if the caller is cancelled.

#### Scenario: Hard owner is exhausted by the provider

- **WHEN** hard-owner selection returns upstream exhaustion with a reset
- **THEN** the selection result preserves that reset

#### Scenario: A rejected recovery probe is cancelled during cleanup

- **WHEN** a recovery probe wrote provisional affinity but cannot commit its reservation
- **AND** the request is cancelled while releasing the lease
- **THEN** the lease and reservation are released and any still-current provisional affinity is restored

#### Scenario: Another request writes affinity to the same account

- **WHEN** an independent request writes a binding to the same account before a cancelled probe writes or after its provisional write
- **THEN** probe cleanup keeps the independent binding

#### Scenario: A capped soft owner becomes routable

- **WHEN** a capped soft owner's cooldown expires during selection
- **AND** cap spillover is permitted and an uncapped sibling can serve the request
- **THEN** the capped owner is excluded from the draw

### Requirement: Pinned WebSocket denial and expired-frame ownership

When required-owner selection returns a local usage-limit denial, the WebSocket MUST forward the denial for that owner without selecting a sibling. The WebSocket MUST publish finalization ownership for an expired pending frame before cancellation can strand the removed frame.

#### Scenario: Pinned WebSocket owner reaches its reserve

- **WHEN** a previous-response WebSocket request requires an owner whose reserve blocks admission
- **THEN** it receives the local usage-limit denial and no sibling receives the request

#### Scenario: Cancellation during expired-frame handoff

- **WHEN** the WebSocket removes an expired pending frame
- **AND** the caller is cancelled as ownership transfers
- **THEN** a registered finalization task remains responsible for its settlement

### Requirement: Capped historical usage samples

Capped historical usage reads MUST exclude no-data placeholders before applying the row cap.

#### Scenario: Newest history row has no measurement

- **GIVEN** a placeholder is newer than a measured row in the same window
- **WHEN** the history read permits only one row
- **THEN** it returns the measured row

### Requirement: Provisional probe affinity compare and set

A provisional probe affinity write MUST preserve a binding committed after its owner lookup. Probe cleanup MUST restore affinity only after the probe has confirmed its own write. Cleanup MUST propagate request cancellation even when affinity rollback fails.

#### Scenario: Another request rebinds affinity before the probe writes

- **GIVEN** a recovery probe has observed the current affinity
- **WHEN** another request changes that binding before the probe writes
- **THEN** the probe preserves the newer binding and retries selection

#### Scenario: Same-account affinity refresh shares a clock tick

- **WHEN** a normal affinity refresh writes the same owner during the same clock tick as its previous write
- **THEN** a probe using the earlier observation cannot overwrite it

#### Scenario: A competing binding wins while a probe write is cancelled

- **WHEN** cancellation interrupts the probe's wait for its provisional write
- **AND** a different request won the write for that key
- **THEN** cleanup releases the probe's admission and leaves the winning binding in place

#### Scenario: Affinity rollback fails during cancellation

- **WHEN** a cancelled recovery probe releases its lease and reservation
- **AND** restoring its provisional affinity fails
- **THEN** the original cancellation propagates and the rollback error is logged

### Requirement: Sticky grace and seed initialization respect admission

A capped soft owner MUST NOT win a rate-limit grace draw when the request permits cap spillover. A first thread that can use an eligible healthy account MUST defer discretionary recovery-probe admission until its process seed is initialized. The thread binding and seed MUST use the existing atomic write.

#### Scenario: Capped soft owner is inside its grace window

- **GIVEN** the soft owner is at its lease cap and its rate limit resets within the grace window
- **AND** the request permits cap spillover and an eligible sibling has capacity
- **WHEN** the proxy selects an account
- **THEN** the eligible sibling can serve the request and the soft affinity is retained

#### Scenario: The first thread encounters a due recovery probe

- **GIVEN** the process seed is absent and a healthy eligible account is available
- **WHEN** a first thread would require a recovery-probe reservation
- **THEN** selection defers the probe and persists the admitted thread and process seed together

### Requirement: Direct WebSocket dispatch respects account availability

Before forwarding each new response.create frame on a direct WebSocket, the service MUST check the cluster-coherent routing-unavailable state after admission and capacity waits. If its socket account is unavailable, it MUST reject that unsent request, release its API-key and response-create reservations, and record the failure. It MUST NOT dispatch it upstream, select another account, discard its context anchors, close the shared socket, or interrupt already dispatched responses. A request whose client supplied previous_response_id MUST receive previous_response_owner_unavailable; other requests MUST receive preferred_account_unavailable. The rejection log MUST survive account deletion and MUST NOT reference an account that did not accept the frame. The check MUST NOT add a per-frame database read. After reactivation, a valid continuation MUST be able to reuse the same open upstream and unchanged previous_response_id without full history retransmission.

#### Scenario: Pause blocks the next continuation
- **GIVEN** a direct WebSocket has completed a response on account A
- **AND** A is subsequently paused
- **WHEN** the client submits a delta referring to that response
- **THEN** only the new request fails with previous_response_owner_unavailable
- **AND** the frame is not sent upstream and account A's socket and anchors remain intact

#### Scenario: Reactivation resumes without replay
- **GIVEN** a continuation was rejected because account A was paused
- **WHEN** A is reactivated and the client resubmits that continuation on the same socket
- **THEN** the original upstream receives its unchanged parent and delta only
- **AND** no alternate account is selected

#### Scenario: Pause during admission
- **GIVEN** a new response-create waits for capacity on an open socket
- **WHEN** its account becomes unavailable before dispatch
- **THEN** the request is rejected and all of its reservations are released

#### Scenario: Existing response drains while new work is rejected
- **GIVEN** account A already has a response streaming on the socket
- **WHEN** A is paused and another response-create arrives
- **THEN** only the unsent request is rejected and the existing response can complete

#### Scenario: Fresh frames are also blocked
- **GIVEN** an open socket belongs to unavailable account A
- **WHEN** a response-create without previous_response_id arrives
- **THEN** it fails with preferred_account_unavailable without dispatch or account switching

### Requirement: New direct WebSockets can use newly imported accounts

On a new socket's first response-create, a missing account in the routing
snapshot MAY trigger a bounded committed-status read after admission. The
observation MUST preserve newer pause and removal decisions. A missing or
unavailable row MUST fail closed. Later frames MUST use the routing cache.

#### Scenario: A fresh import is missing from a stale routing snapshot

- **GIVEN** the socket selected a newly imported account absent from the routing snapshot
- **WHEN** its first response-create reaches dispatch and the committed row is routable
- **THEN** the first frame can dispatch and subsequent frames use the cache

#### Scenario: The selected account becomes unavailable before its first send

- **GIVEN** a new socket selected an account absent from the routing snapshot
- **WHEN** committed status or a newer cache mark indicates unavailability before dispatch
- **THEN** the unsent request is rejected without sending a frame
