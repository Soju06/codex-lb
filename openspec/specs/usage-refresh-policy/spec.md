# usage-refresh-policy Specification

## Purpose
Define how background usage refresh reacts to auth-like failures without permanently hammering bad accounts.

## Requirements

### Requirement: Usage refresh cools down repeated auth-like failures

Background usage refresh MUST apply a cooldown to accounts that repeatedly fail usage refresh with ambiguous `401` or `403` responses. Accounts in that cooldown window MUST be skipped until the cooldown expires or a later successful refresh clears it.

#### Scenario: Zero-capacity monthly primary does not keep free accounts rate-limited
- **GIVEN** a free-plan account whose persisted status is `rate_limited`
- **AND** its latest primary usage row is a zero-capacity non-5h window (for example a monthly upstream snapshot)
- **AND** its normalized quota state reports available monthly quota
- **WHEN** codex-lb derives account status for account summaries or proxy runtime state
- **THEN** the non-5h primary row is ignored for rate-limit recovery
- **AND** the account is treated as `active`
- **AND** downstream account views keep the monthly-only quota presentation

### Requirement: Usage refresh deactivates on clear deactivation signals

The system MUST change an account to `deactivated` or `reauth_required` during
usage refresh only when the upstream error contains an explicit,
account-specific terminal signal. A recognized permanent-failure error code
MUST be mapped through the existing permanent-failure account-status policy,
and an error message that explicitly says the account is deactivated MUST mark
the account `deactivated`. For example, the re-authentication codes
`token_invalidated`, `token_expired`, and `app_session_terminated` map to
`reauth_required` through that policy (non-normative; the code list lives in
`app/core/balancer/logic.py`). A bare HTTP status, including `402` or `404`, MUST
NOT change account status or routing availability and MUST remain a refresh
failure for existing logging, error accounting, and later refresh retries.

#### Scenario: Bare usage 404 preserves account status

- **GIVEN** an account eligible for background usage refresh
- **WHEN** the usage endpoint returns HTTP `404` without an explicit permanent-failure code or deactivation message
- **THEN** the account's current status is unchanged
- **AND** the account is not marked routing-unavailable
- **AND** the response is recorded as a refresh failure and a later refresh cycle may retry it

#### Scenario: Bare usage 402 preserves account status

- **GIVEN** an account eligible for background usage refresh
- **WHEN** the usage endpoint returns HTTP `402` without an explicit permanent-failure code or deactivation message
- **THEN** the account's current status is unchanged
- **AND** the account is not marked routing-unavailable
- **AND** the response is recorded as a refresh failure and a later refresh cycle may retry it

#### Scenario: Usage 401 app session terminated requires re-authentication

- **WHEN** usage refresh receives HTTP `401`
- **AND** the upstream error code is `app_session_terminated`
- **THEN** the account is marked `reauth_required`
- **AND** later usage refresh cycles skip that account until re-authentication

#### Scenario: Explicit usage deactivation message deactivates account

- **WHEN** usage refresh receives an error whose message says `your OpenAI account has been deactivated`
- **AND** the error has no recognized permanent-failure code
- **THEN** the account is marked `deactivated`
- **AND** the account is marked routing-unavailable

### Requirement: token_expired at the refresh boundary deactivates the account

The system MUST treat OAuth refresh credential-token or session errors as
permanent refresh-token/session failures. Codes include `token_expired`,
`app_session_terminated`, `invalid_grant`, `refresh_token_expired`,
`refresh_token_reused`, and `refresh_token_invalidated`. The affected account
MUST be marked `reauth_required` and removed from the routing pool until it is
re-authenticated.

Before persisting a permanent refresh failure, the system MUST re-read the
account's token material from the database with a real SELECT that bypasses
session identity caches, MUST NOT downgrade the account when the refresh token
rotated after the failed attempt began (returning the rotated tokens instead),
and MUST apply the status downgrade with a compare-and-set conditioned on the
freshly observed account state including the refresh-token ciphertext, so a
concurrent re-authentication or rotation — even one that leaves
status/reason/reset untouched — is never overwritten.

When that status compare-and-set misses, a ciphertext change MUST NOT by itself
be treated as a rotation to defer to: because token ciphertext is
non-deterministic, a concurrent re-authentication or import can re-encrypt the
SAME refresh-token plaintext to different bytes between the fresh re-read and
the write. The system MUST compare the freshly observed refresh-token material
against the material this attempt exchanged by decrypted-plaintext fingerprint.
When the fingerprint is genuinely different the system MUST adopt the stored row
without downgrading, and MUST return those rotated tokens to the caller (rather
than returning the success/no-op sentinel that lets the caller re-raise the
original permanent error) — whether the genuine difference is observed at the
initial fresh re-read or only after a status compare-and-set miss. Re-raising in
the compare-and-set-miss window would send proxy callers into the permanent-failure
path (for example `LoadBalancer.mark_permanent_failure()`), whose status write is
NOT guarded by this refresh-token compare-and-set, so it would clobber the peer's
valid rotation with `reauth_required` and tear down sessions for an account a peer
just repaired. When the fingerprint is unchanged — the account is still
holding the very material that just failed permanently — the system MUST re-read
and retry the compare-and-set against the freshly observed ciphertext (bounded)
so the downgrade lands, rather than skipping the status write and leaving the
account active with dead credentials.

When the bounded status-downgrade compare-and-set is EXHAUSTED without ever
landing — a sustained same-plaintext re-encryption storm the system cannot win
an atomic compare-and-set window against, with no genuinely different peer
rotation ever observed — the system MUST NOT return the success/no-op sentinel
that re-raises the original permanent error, and MUST NOT fall back to an
unconditional (unguarded) status write. Because the system could not
authoritatively persist `reauth_required` under the ciphertext guard, re-raising
the permanent error would send proxy callers into the permanent-failure path (for
example `LoadBalancer.mark_permanent_failure()`), whose status write is NOT
guarded by this refresh-token compare-and-set — so in the storm, or if a genuine
peer re-authentication/import rotation lands after the final re-read but before
that unguarded write, it would clobber a repaired account with `reauth_required`,
the exact clobber the compare-and-set guards prevent. The system MUST instead
raise a transient (non-permanent, transport-level) refresh error that is not
recorded in the permanent-failure cooldown, so the caller retries the whole
refresh once the contention clears rather than running the unguarded permanent
mark. This transient escalation applies ONLY to contention-driven exhaustion
while the account still holds the failed material; a status compare-and-set that
SUCCEEDS still stands as a real permanent failure, and a genuinely different peer
rotation observed on re-read is still adopted as a repair.

#### Scenario: Refresh-time `app_session_terminated` is classified as permanent

- **WHEN** `classify_refresh_error("app_session_terminated")` is evaluated
- **THEN** it returns `True`

#### Scenario: Refresh-time `app_session_terminated` requires re-authentication

- **WHEN** `AuthManager.refresh_account` receives a
  `RefreshError("app_session_terminated", ..., is_permanent=True)` from
  `refresh_access_token`
- **THEN** the account is transitioned to `REAUTH_REQUIRED`
- **AND** the reason references the re-login requirement so the dashboard can
  surface it
- **AND** the account is no longer selected by the load balancer until it is
  re-authenticated

#### Scenario: Concurrent rotation loser receives refresh_token_reused

- **GIVEN** another replica rotated the account's refresh token and committed
  while this replica's exchange with the old token was in flight
- **WHEN** this replica's exchange fails with `refresh_token_reused`
- **THEN** no `reauth_required` write occurs
- **AND** this replica returns the rotated tokens from the database

#### Scenario: Status CAS misses on a re-encryption of the same failing token

- **GIVEN** this replica's exchange failed permanently and the account still
  holds the same refresh-token plaintext that failed
- **AND** a concurrent re-authentication/import re-encrypted that SAME plaintext
  to different ciphertext between the fresh re-read and the status CAS, so the
  CAS misses while status/reason/reset are unchanged
- **WHEN** the guard re-reads and finds the refresh-token fingerprint unchanged
- **THEN** it retries the status CAS against the freshly observed ciphertext and
  lands the `reauth_required` downgrade
- **AND** it does not leave the account active with the dead credentials

#### Scenario: Peer rotation lands in the status-CAS-miss window

- **GIVEN** this replica's exchange failed permanently and the fresh re-read
  still showed the same failing refresh-token material
- **AND** a concurrent re-authentication/rotation committed a genuinely
  different refresh token between that fresh re-read and the status CAS, so the
  CAS misses
- **WHEN** the guard re-reads and finds the refresh-token fingerprint now
  genuinely different from the material this attempt exchanged
- **THEN** it adopts the stored row and returns the peer's rotated tokens to the
  caller
- **AND** no `reauth_required` write occurs and the original permanent error is
  not re-raised, so the caller does not enter the permanent-failure path for the
  already-repaired account

#### Scenario: Status CAS exhausts on a same-plaintext re-encryption storm

- **GIVEN** this replica's exchange failed permanently and the account still
  holds the same refresh-token plaintext that failed
- **AND** a sustained concurrent re-encryption of that SAME plaintext keeps
  shifting the observed ciphertext, so every conditional status compare-and-set
  misses through the bounded retry budget with no genuinely different peer
  rotation ever observed
- **WHEN** the bounded status-downgrade compare-and-set is exhausted without ever
  landing
- **THEN** the guard raises a transient, non-permanent (transport-level) refresh
  error that is not recorded in the permanent-failure cooldown
- **AND** it does not write `reauth_required` and does not fall back to an
  unconditional status write
- **AND** the original permanent error is not re-raised, so the caller retries
  the whole refresh rather than running the unguarded
  `LoadBalancer.mark_permanent_failure()` path that could clobber a concurrent
  peer rotation

### Requirement: Usage capacity recognizes upstream ChatGPT plan types

The system MUST recognize account plan types returned by upstream ChatGPT auth and usage payloads when calculating absolute usage capacity. `prolite` MUST be treated as a supported account plan with Plus x5 capacity values (`1125.0` primary and `37800.0` secondary), while preserving the stored plan type value for display and request-log context.

#### Scenario: Pro Lite account contributes aggregate remaining credits

- **GIVEN** an active account whose stored `plan_type` is `prolite`
- **AND** its latest primary and secondary usage rows report `used_percent` below 100
- **WHEN** the system builds usage window summaries or per-account remaining credit values
- **THEN** the account contributes `1125.0` primary capacity and `37800.0` secondary capacity
- **AND** the computed remaining credits are non-zero according to the reported usage percent

### Requirement: Pro Lite accounts are eligible for Pro-gated models

The system MUST treat stored `prolite` account plan types as Pro-equivalent when evaluating model registry plan eligibility, while preserving the stored `prolite` value for display and request-log context.

#### Scenario: Pro Lite account can be selected for a Pro-gated model

- **GIVEN** an active account whose stored `plan_type` is `prolite`
- **AND** its latest primary and secondary usage rows are below the configured usage threshold
- **AND** the requested model is allowed for `pro` accounts by the model registry
- **WHEN** proxy account selection evaluates eligible accounts for the requested model
- **THEN** the Pro Lite account remains eligible for selection
- **AND** the selection does not fail with `no_accounts`

### Requirement: Background usage refresh reconciles recoverable blocked statuses

Background usage refresh SHALL reconcile persisted `rate_limited` and `quota_exceeded` accounts back to `active` after it writes fresh usage snapshots that prove the blocked window has recovered. This reconciliation SHALL be recovery-only and SHALL NOT promote `active` accounts into blocked statuses. For `rate_limited` accounts, recovery evidence SHALL come from the most recently recorded main-window row: when a post-block refresh no longer reports a short primary window and the last primary sample's own reset deadline has elapsed (or no primary sample exists), a fresh long-window row recorded after the block that still reports usage below `100%` proves recovery. While the last primary sample still claims an unexpired window (or omits reset metadata), or the newer long-window row is itself exhausted, primary freshness SHALL keep gating recovery.

A future persisted `reset_at` SHALL continue to block ordinary recovery except for a `rate_limited` Free account whose monthly usage history proves that the specific monthly window associated with the current block reset. This exception MUST require `blocked_at` and a future persisted `reset_at`, at least 30 seconds elapsed after `blocked_at`, a monthly baseline recorded strictly after `blocked_at` whose `reset_at` matches the persisted marker within five seconds, a real temporal reset in an adjacent monthly pair at or after that baseline, and both the transition's after sample and the latest monthly sample recorded after `blocked_at` with usage below `100%`. The reset pair MAY come from the current refresh or be selected from adjacent persisted post-block samples so recovery survives a process restart and tolerates sliding reset deadlines without comparing non-neighboring rows. Availability without that matching anchored transition, reset timestamp jitter, an exhausted latest window, or evidence for a non-Free account MUST NOT override the persisted cooldown.

Every recovery write MUST compare the current status, deactivation reason, `reset_at`, and `blocked_at`. A successful write SHALL set the account to `active` and clear the deactivation reason and both block markers. A compare-and-set miss MUST preserve the newer row and MUST NOT make the stale account snapshot eligible for warm-up.

#### Scenario: Scheduler recovers a stale rate-limited account from fresh primary usage
- **WHEN** an account is persisted as `rate_limited`
- **AND** the persisted rate-limit reset deadline has already elapsed
- **AND** a later background usage refresh writes a fresh primary usage row recorded after the persisted block marker
- **AND** that primary usage row reports usage below `100%`
- **THEN** the scheduler marks the account `active`
- **AND** it clears persisted `reset_at` and `blocked_at`

#### Scenario: Scheduler recovers a rate-limited account that never had a primary row
- **WHEN** an account is persisted as `rate_limited` with no stored primary-slot row at all
- **AND** the persisted rate-limit reset deadline has already elapsed
- **AND** a later background usage refresh records a fresh long-window row below `100%` after the persisted block marker
- **THEN** the scheduler marks the account `active`
- **AND** it clears persisted `reset_at` and `blocked_at`

#### Scenario: Scheduler recovers a rate-limited account when upstream stops reporting the primary window
- **WHEN** an account is persisted as `rate_limited`
- **AND** the persisted rate-limit reset deadline has already elapsed
- **AND** the last primary usage sample's own reset deadline has also elapsed
- **AND** a later background usage refresh records only a long-window usage row after the persisted block marker
- **AND** that long-window row reports usage below `100%`
- **THEN** the scheduler marks the account `active`
- **AND** it clears persisted `reset_at` and `blocked_at`

#### Scenario: Unexpired primary sample keeps gating recovery evidence
- **WHEN** an account is persisted as `rate_limited`
- **AND** the last primary usage sample predates the block but still claims an unexpired reset deadline
- **AND** a later refresh recorded only a fresh long-window row
- **AND** no qualifying reset-confirmed Free monthly transition matches the current block
- **THEN** the account stays `rate_limited` until fresh primary evidence arrives, the primary sample's reset deadline elapses, or a qualifying monthly reset is confirmed

#### Scenario: Scheduler recovers a legacy rate-limited account without a block marker
- **WHEN** an account is persisted as `rate_limited`
- **AND** the persisted rate-limit reset deadline has already elapsed
- **AND** the account has no persisted block marker
- **AND** a later background usage refresh writes a recent primary usage row that reports usage below `100%`
- **THEN** the scheduler marks the account `active`
- **AND** it clears persisted `reset_at`

#### Scenario: Scheduler preserves legacy rate-limited accounts without recent primary usage
- **WHEN** an account is persisted as `rate_limited`
- **AND** the persisted rate-limit reset deadline has already elapsed
- **AND** the account has no persisted block marker
- **AND** the latest primary usage row is not recent enough to prove background refresh recovery
- **AND** no newer long-window row proves a post-block refresh
- **THEN** the scheduler leaves the account `rate_limited`

#### Scenario: Scheduler preserves an unexpired rate-limit cooldown
- **WHEN** an account is persisted as `rate_limited`
- **AND** its persisted rate-limit reset deadline is still in the future
- **AND** a later background usage refresh writes fresh available usage
- **AND** no qualifying reset-confirmed Free monthly transition matches the current block
- **THEN** the scheduler leaves the account `rate_limited`

#### Scenario: Confirmed Free monthly reset recovers before a stale deadline
- **GIVEN** a Free account is persisted as `rate_limited` with `blocked_at` more than 30 seconds ago and a future `reset_at`
- **AND** a monthly baseline recorded strictly after `blocked_at` has a reset deadline within five seconds of the persisted marker
- **WHEN** background usage refresh confirms a real transition in an adjacent monthly pair at or after that matching baseline
- **AND** the transition's after sample and latest monthly sample were recorded after `blocked_at` and report usage below `100%`
- **THEN** the scheduler atomically marks the account `active` before the stale persisted deadline
- **AND** it clears `reset_at`, `blocked_at`, and the deactivation reason

#### Scenario: Persisted monthly transition recovers after scheduler restart
- **GIVEN** a qualifying Free monthly reset transition was persisted after `blocked_at`
- **AND** the scheduler process restarts after the transition is no longer the current in-memory before/after pair
- **WHEN** the restarted scheduler refreshes the still-`rate_limited` account before its stale persisted deadline
- **THEN** it may use a matching persisted baseline plus a later adjacent monthly transition pair as reset evidence
- **AND** it recovers the account through the same marker-guarded transition

#### Scenario: A baseline at the exact block timestamp cannot shadow a later valid baseline
- **GIVEN** persisted monthly history contains a reset-matching row recorded exactly at `blocked_at`
- **AND** a later row recorded strictly after `blocked_at` matches the same persisted reset marker
- **AND** an adjacent reset transition follows that later row
- **WHEN** the restarted scheduler resolves persisted recovery evidence
- **THEN** it MUST ignore the row recorded exactly at `blocked_at`
- **AND** it MUST use the later matching baseline to evaluate the qualifying transition

#### Scenario: An unanchored current transition cannot mask persisted recovery evidence
- **GIVEN** the current monthly before/after pair confirms a reset whose baseline does not match the blocked Free account's persisted reset marker
- **AND** persisted monthly history contains an eligible post-block baseline plus a qualifying adjacent reset transition
- **WHEN** the scheduler resolves monthly reset evidence
- **THEN** it MUST scan persisted history instead of short-circuiting on the unanchored current pair
- **AND** it MUST use evidence anchored to the persisted block marker for recovery and warm-up

#### Scenario: Minimum post-block floor prevents immediate recovery
- **GIVEN** a Free account was marked `rate_limited` less than 30 seconds ago
- **AND** monthly samples otherwise appear to prove a reset with available quota
- **WHEN** background usage refresh evaluates recovery
- **THEN** the account remains `rate_limited` with both block markers intact

#### Scenario: Mismatched monthly baseline does not recover the current block
- **GIVEN** a Free account has a future persisted rate-limit deadline
- **AND** monthly history contains a real reset transition whose baseline deadline differs from that marker by more than five seconds
- **WHEN** background usage refresh evaluates recovery
- **THEN** the transition is not treated as evidence for the current block
- **AND** the account remains `rate_limited`

#### Scenario: Later exhausted monthly state defeats older recovery evidence
- **GIVEN** a Free account has a qualifying post-block monthly reset transition whose after sample reports available quota
- **AND** its latest monthly sample reports usage at or above `100%`
- **WHEN** background usage refresh evaluates recovery
- **THEN** the account remains blocked

#### Scenario: Plus primary exhaustion is not released by monthly evidence
- **GIVEN** a Plus account is persisted as `rate_limited`
- **AND** its current primary usage reports `100%`
- **WHEN** background usage refresh observes available long-window usage or an unrelated reset transition
- **THEN** the account remains `rate_limited`

#### Scenario: Scheduler recovers a stale quota-exceeded account from fresh secondary usage
- **WHEN** an account is persisted as `quota_exceeded`
- **AND** a later background usage refresh writes a fresh secondary usage row that reports usage below `100%`
- **THEN** the scheduler marks the account `active`
- **AND** it clears persisted `reset_at` and `blocked_at`

#### Scenario: Scheduler does not tighten active accounts into blocked statuses
- **WHEN** background usage refresh evaluates an account currently persisted as `active`
- **THEN** the scheduler does not change that account to `rate_limited` or `quota_exceeded`

#### Scenario: Scheduler ignores stale pre-block recovery evidence
- **WHEN** an account is persisted as `rate_limited`
- **AND** the latest primary usage row was recorded before the persisted block marker
- **AND** no newer long-window row or qualifying post-block monthly reset transition proves recovery
- **THEN** the scheduler leaves the account blocked

#### Scenario: Scheduler skips recovery when the account row changed concurrently
- **WHEN** background usage refresh determines that a blocked account is recoverable
- **AND** the persisted account status, reason, or reset markers change before the scheduler writes recovery
- **THEN** the scheduler skips the stale recovery write
- **AND** warm-up does not use that stale recovery decision

#### Scenario: Scheduler clears stale deactivation reasons on recovery
- **WHEN** background usage refresh recovers a `rate_limited` or `quota_exceeded` account to `active`
- **THEN** the scheduler writes `deactivation_reason` as `NULL`

### Requirement: Usage refresh does not trust elapsed reset windows

Background usage refresh MUST treat a latest usage row as stale when that row's `reset_at` timestamp is in the past, even when the row's `recorded_at` timestamp is still within the normal refresh interval — unless a strictly newer main-window row exists for the same account. When a later fetch recorded a sibling-window row after the elapsed row, upstream demonstrably no longer reports the elapsed window, and the newest row's freshness governs the account instead.

#### Scenario: Past reset_at bypasses freshness

- **GIVEN** the latest usage row was recorded within the normal refresh interval
- **AND** that row's `reset_at` timestamp has already elapsed
- **AND** no strictly newer main-window row exists for the account
- **WHEN** background usage refresh evaluates the account
- **THEN** the row is treated as stale
- **AND** codex-lb attempts a fresh upstream usage fetch

#### Scenario: Newer sibling row supersedes an elapsed primary row

- **GIVEN** an account whose latest primary row has an elapsed `reset_at`
- **AND** a later refresh recorded a secondary-window row within the normal refresh interval
- **WHEN** background usage refresh evaluates the account
- **THEN** the account is treated as fresh
- **AND** codex-lb does not fetch upstream usage again until the newest row ages out or its own reset elapses

#### Scenario: Secondary-only accounts are fresh by their newest row

- **GIVEN** an account with no primary-slot row at all because upstream omitted the short window
- **AND** a fresh secondary-window row within the normal refresh interval
- **WHEN** background usage refresh evaluates the account
- **THEN** the account is treated as fresh instead of fetching on every sweep visit

### Requirement: Blocked accounts refresh once their reset deadline elapses

When an account is `RATE_LIMITED` or `QUOTA_EXCEEDED` and its persisted `reset_at` timestamp has elapsed, background usage refresh MUST bypass the normal freshness interval so the account can recover from the upstream post-reset state. The bypass MUST NOT apply before the persisted reset deadline elapses.

#### Scenario: Quota-exceeded account with fresh primary row reaches reset deadline

- **GIVEN** an account is marked `QUOTA_EXCEEDED`
- **AND** the account's persisted `reset_at` timestamp has elapsed
- **AND** the latest primary usage row is still within the normal refresh interval
- **WHEN** background usage refresh evaluates the account
- **THEN** codex-lb performs an upstream usage fetch instead of waiting for the primary row to age out

#### Scenario: Rate-limited account reaches reset deadline

- **GIVEN** an account is marked `RATE_LIMITED`
- **AND** the account's persisted `reset_at` timestamp has elapsed
- **WHEN** background usage refresh evaluates the account
- **THEN** codex-lb performs an upstream usage fetch instead of waiting for the normal refresh interval

### Requirement: Credit-backed secondary quota remains usable

When account status is derived from persisted usage snapshots, an exhausted secondary-window usage percentage MUST NOT by itself mark an account `quota_exceeded` if the governing usage snapshot reports usable credit-backed capacity. Usable credit-backed capacity is present when `credits_unlimited` is true, `credits_has` is true, or `credits_balance` is positive.

This credit-aware interpretation MUST be shared by proxy account selection and account/dashboard summary status mapping so an account selected as usable by the proxy is not simultaneously displayed as `quota_exceeded` in the operator summary. Exhausted primary-window usage MUST still take precedence as `rate_limited`, and paused or deactivated accounts MUST NOT be reactivated solely because a usage snapshot reports usable credits.

#### Scenario: Secondary quota exhausted with credits remains active

- **GIVEN** an account is persisted as `quota_exceeded`
- **AND** its governing secondary-window usage reports `used_percent >= 100`
- **AND** the same usage snapshot reports usable credit-backed capacity
- **WHEN** proxy selection or account-summary mapping derives the effective status
- **THEN** the effective status is `active`

#### Scenario: Exhausted primary window keeps rate-limit precedence

- **GIVEN** an account has usable credit-backed capacity in its usage snapshot
- **AND** its primary-window usage reports `used_percent >= 100`
- **WHEN** proxy selection or account-summary mapping derives the effective status
- **THEN** the effective status is `rate_limited`

#### Scenario: Operator-disabled states are preserved

- **GIVEN** an account is `paused` or `deactivated`
- **AND** its usage snapshot reports usable credit-backed capacity
- **WHEN** proxy selection or account-summary mapping derives the effective status
- **THEN** the account remains `paused` or `deactivated`

### Requirement: Reset-confirmed limit warm-up

The system SHALL support an optional limit warm-up mechanism that is disabled by default. When enabled globally and for an account, background usage refresh MAY send one minimal upstream Responses request after it confirms that a selected quota window moved into a newly available reset window. Eligibility SHALL depend on a real reset transition and the configured post-reset availability gate, not on whether the previous window was exhausted. The legacy `limit_warmup_exhausted_threshold_percent` setting MUST NOT gate reset-confirmed eligibility.

Background usage refresh MUST complete any applicable blocked-status reconciliation before warm-up evaluation. Candidate evaluation and the sender's fresh preflight check MUST both require the account to be `active`; paused, deactivated, `reauth_required`, `rate_limited`, and `quota_exceeded` accounts MUST NOT receive warm-up traffic. When a reset-confirmed recovery uses persisted transition evidence, warm-up SHALL reuse that same before/after pair so the new account/window/reset tuple enters the ordinary durable deduplication path.

The configured `limit_warmup_cooldown_seconds` SHALL gate only staggered idle warm-up candidates. It MUST NOT suppress a reset-confirmed candidate for a distinct account/window/reset tuple, which remains protected by the durable atomic attempt claim for that tuple.

#### Scenario: Warm-up follows a real reset regardless of prior usage
- **GIVEN** limit warm-up is enabled globally and for an active account
- **AND** the account's previous usage sample for a selected window reports any usage below or at exhaustion
- **WHEN** background usage refresh records a newer sample that proves a real reset for that window and satisfies the configured availability gate
- **THEN** the system sends at most one warm-up request for that account/window/reset tuple

#### Scenario: Staggered idle cooldown does not suppress a distinct reset tuple
- **GIVEN** an account has a recent warm-up attempt inside `limit_warmup_cooldown_seconds`
- **AND** background usage refresh confirms a different selected account/window/reset tuple
- **WHEN** reset-confirmed warm-up evaluates the new tuple
- **THEN** the staggered idle cooldown MUST NOT suppress that candidate
- **AND** the durable attempt claim MUST still prevent another send for an already claimed identical tuple

#### Scenario: Warm-up is skipped unless reset is confirmed
- **GIVEN** limit warm-up is enabled globally and for an account
- **WHEN** background usage refresh records a newer available sample without a real selected-window reset transition
- **THEN** the system MUST NOT send a reset-confirmed warm-up request for that sample

#### Scenario: Warm-up is not triggered by upstream reset_at timestamp jitter
- **GIVEN** limit warm-up is enabled globally and for an account
- **WHEN** background usage refresh records a newer sample whose `reset_at` advanced by less than 60 seconds as upstream timestamp jitter
- **THEN** the system MUST NOT send a warm-up request for that account/window/reset tuple

#### Scenario: Warm-up is opt-in and safe by default
- **GIVEN** background usage refresh is preparing to evaluate limit warm-up candidates
- **WHEN** global limit warm-up is disabled
- **OR** the account is not opted in
- **THEN** background usage refresh MUST NOT send warm-up traffic

#### Scenario: Warm-up uses fresh opt-in state after usage refresh
- **GIVEN** an account was loaded before a background usage refresh cycle
- **AND** the account's limit warm-up opt-in changes while the refresh cycle is running
- **WHEN** the scheduler evaluates warm-up candidates after writing usage samples
- **THEN** the scheduler MUST evaluate the latest persisted opt-in value rather than the stale in-session account object

#### Scenario: Warm-up respects unsafe account states
- **WHEN** an account is paused, deactivated, `reauth_required`, rate-limited, quota-exceeded, or in an auth-refresh failure path
- **THEN** limit warm-up MUST NOT send traffic for that account

#### Scenario: Reset recovery completes before warm-up
- **GIVEN** an opted-in Free account is `rate_limited` and has qualifying monthly reset evidence
- **WHEN** marker-guarded recovery succeeds
- **THEN** the scheduler first persists the account as `active` and clears its block markers
- **AND** only then may it evaluate the same monthly reset tuple for warm-up

#### Scenario: Recovery race prevents warm-up from stale evidence
- **GIVEN** reset evidence makes a blocked account appear recoverable
- **AND** a concurrent write changes its status or block markers before recovery persists
- **WHEN** the recovery compare-and-set misses
- **THEN** the stale scheduler snapshot remains ineligible for warm-up

#### Scenario: Sender rejects an account re-blocked after candidate creation
- **GIVEN** an active account produced a valid warm-up candidate
- **AND** the account becomes blocked before upstream warm-up traffic begins
- **WHEN** the sender reloads the account state
- **THEN** it does not send the warm-up request

#### Scenario: Warm-up attempts are durable and deduplicated
- **WHEN** multiple refresh workers observe the same account/window/reset candidate
- **THEN** the database permits at most one persisted attempt for that tuple
- **AND** later refresh cycles skip that tuple after a prior attempt exists

#### Scenario: Persisted recovery evidence shares the warm-up tuple
- **GIVEN** a scheduler restart causes recovery to use a persisted monthly before/after transition
- **WHEN** the recovered active account reaches warm-up evaluation
- **THEN** warm-up derives the candidate from that same transition's new reset deadline
- **AND** an existing attempt for the account/monthly/reset tuple prevents another send

#### Scenario: Staggered idle warm-up pre-starts rolling primary windows
- **GIVEN** limit warm-up and staggered idle warm-up are enabled globally
- **AND** multiple active accounts are opted into limit warm-up
- **AND** an opted-in account has a healthy idle short-window primary usage sample (any sample reporting a duration over 24 hours is not eligible) with `used_percent` at or below the configured `limit_warmup_idle_threshold_percent`
- **AND** no prior warm-up attempt places the account inside the configured cooldown
- **AND** the usage sample was refreshed for the current cycle
- **WHEN** background usage refresh evaluates that account inside its deterministic stagger slot
- **THEN** the system MUST attempt to send one minimal upstream warm-up request for that account's current rolling-window cycle, whose length is the account's observed primary window duration (defaulting to 300 minutes when duration metadata is missing)
- **AND** the system MUST NOT send another staggered idle warm-up for that same account/cycle tuple
- **AND** account slots MUST be spread deterministically across the account's rolling window so restarts do not align all opted-in accounts into the same phase

#### Scenario: Staggered idle warm-up is skipped for accounts with real usage
- **GIVEN** staggered idle warm-up is enabled globally
- **AND** an active opted-in account has a short-window primary usage sample with `used_percent` above the configured `limit_warmup_idle_threshold_percent`
- **WHEN** background usage refresh evaluates that account
- **THEN** the system MUST NOT send staggered idle warm-up traffic for that account

#### Scenario: Staggered idle warm-up remains opt-in
- **GIVEN** limit warm-up is enabled globally and for an account
- **AND** staggered idle warm-up is disabled
- **WHEN** background usage refresh observes an idle short-window primary sample that is not a reset-confirmed transition
- **THEN** limit warm-up MUST NOT send synthetic traffic for that idle sample

### Requirement: Staggered idle warm-up anchors sliding cycles and excludes long-window cohorts

When an idle short-window primary sample reports a sliding `reset_at` near `observed_at + window_seconds`, staggered idle scheduling MUST anchor the cycle to a deterministic wall-clock grid instead of the sliding deadline, while preserving durable deduplication once the pre-start establishes a fixed window. The staggered idle cohort MUST exclude accounts whose observed usage shows only long windows (`window_minutes > 1440` or secondary/monthly-only snapshots).

#### Scenario: Sliding reset deadline reaches a non-zero stagger slot once
- **GIVEN** staggered idle warm-up is enabled for multiple eligible short-window accounts
- **AND** an account in a non-zero slot repeatedly reports an idle short-window primary sample whose `reset_at` slides forward as `observed_at + window_seconds`
- **WHEN** background usage refresh evaluates that account across 60-second ticks
- **THEN** the account becomes due at its deterministic wall-clock grid slot and sends at most one `primary_idle` warm-up in that cycle
- **AND** once upstream stabilizes `reset_at` for the started rolling window, durable deduplication prevents a duplicate warm-up for that window

#### Scenario: Long-window-only accounts do not occupy short-window stagger slots
- **GIVEN** a mixed pool containing active opted-in short-window accounts and accounts reporting only weekly or monthly windows (`> 1440` minutes or no primary window)
- **WHEN** the staggered idle cohort is constructed from observed usage
- **THEN** only short-window-eligible accounts determine the stagger index and divisor

### Requirement: Operators can probe an account to wake the upstream limiter

The dashboard MUST expose an admin-only endpoint that sends a single minimal `responses.create` directly to upstream pinned to one account, bypassing load-balancer scoring, then immediately refreshes that account's `/wham/usage` snapshot. The probe request MUST omit `max_output_tokens`, which the Codex Responses endpoint rejects. The endpoint MUST surface the before/after usage and account status so operators can verify whether the upstream limiter re-evaluated.

#### Scenario: Probe wakes the upstream limiter and refreshes usage state
- **WHEN** an operator POSTs to `/api/accounts/{account_id}/probe`
- **AND** the account is `active`, `rate_limited`, or `quota_exceeded`
- **THEN** the service sends one `responses.create` request directly to `{upstream_base_url}/codex/responses` with `stream=true`, `store=false`, and no `max_output_tokens` field
- **AND** the service triggers an immediate `UsageUpdater.refresh_accounts` for that account
- **AND** the response body carries `probe_status_code`, `primary_used_percent_before`, `primary_used_percent_after`, `secondary_used_percent_before`, `secondary_used_percent_after`, `account_status_before`, `account_status_after`

#### Scenario: Probe rejects hard-blocked accounts
- **WHEN** an operator POSTs to `/api/accounts/{account_id}/probe`
- **AND** the account `status` is `paused` or `deactivated`
- **THEN** the endpoint responds `409` with code `account_not_probable`
- **AND** no upstream request is sent

#### Scenario: Dashboard exposes Force probe only for probeable statuses

- **WHEN** the dashboard renders account actions for an account
- **AND** the account `status` is `active`, `rate_limited`, or `quota_exceeded`
- **THEN** the dashboard exposes a Force probe action for that account
- **AND** invoking the action refreshes the account list, dashboard overview, projections, and that account's trends
- **BUT WHEN** the account `status` is `paused` or `deactivated`
- **THEN** the Force probe action is disabled or hidden

#### Scenario: Probe returns 404 for unknown account
- **WHEN** an operator POSTs to `/api/accounts/{account_id}/probe`
- **AND** no account with that id exists
- **THEN** the endpoint responds `404` with code `account_not_found`

### Requirement: Credit-backed usage remains selectable after quota windows fill

When deriving effective account status from upstream usage samples, the system MUST treat the latest credit metadata as an override for secondary quota-derived blocking state. If the latest usage sample with credit metadata reports `credits_has = true`, `credits_unlimited = true`, or `credits_balance > 0`, then secondary quota windows at `100%` MUST NOT by themselves make the account `quota_exceeded`. Primary-window exhaustion MUST keep `rate_limited` precedence even when credits are available.

This override MUST NOT reactivate accounts that are explicitly `paused` or
`deactivated`. When multiple usage samples carry credit metadata, the newest
sample by `recorded_at` MUST be used.

#### Scenario: Credit-backed weekly account remains selectable

- **GIVEN** an account is otherwise routable
- **AND** its weekly usage window reports `used_percent = 100`
- **AND** its primary usage window is below `100`
- **AND** the newest usage sample with credit metadata reports a positive credit balance
- **WHEN** the load balancer derives account state
- **THEN** the derived status remains `active`
- **AND** the account remains eligible for selection

#### Scenario: Credit-backed account remains rate-limited when primary window is exhausted

- **GIVEN** an account is otherwise routable
- **AND** its primary usage window reports `used_percent = 100`
- **AND** the newest usage sample with credit metadata reports a positive credit balance
- **WHEN** the load balancer derives account state
- **THEN** the derived status is `rate_limited`
- **AND** the reset guard points at the primary reset time

#### Scenario: Newer zero-credit sample removes the override

- **GIVEN** an older usage sample reports available credits
- **AND** a newer usage sample reports no credits and zero credit balance
- **WHEN** quota status is derived from usage
- **THEN** the newer zero-credit sample is authoritative
- **AND** a full quota window can still derive `rate_limited` or `quota_exceeded`

#### Scenario: Paused account is not reactivated by credits

- **GIVEN** an account is paused
- **AND** its newest usage sample reports available credits
- **WHEN** quota status is derived from usage
- **THEN** the account remains paused

### Requirement: Free-account quota normalizes to a monthly window

When upstream usage or rate-limit payloads report a single free-account quota window as `primary_window.limit_window_seconds == 2592000` with no `secondary_window`, the system SHALL normalize that payload as a monthly-only quota window rather than as a primary 5h window or a secondary 7d window.

#### Scenario: Monthly free-account payload becomes monthly-only
- **WHEN** usage refresh or rate-limit payload mapping receives `primary_window.limit_window_seconds = 2592000`
- **AND** `secondary_window` is `null`
- **THEN** the system records and exposes the quota as a monthly-only window
- **AND** it does not synthesize a 5h primary or 7d secondary window for that account

### Requirement: Free-account quota capacity applies only to the monthly window

The system SHALL treat the free-account monthly window as the only free-account quota capacity window for overview and summary calculations.

#### Scenario: Free account contributes only monthly quota capacity
- **WHEN** the system computes quota capacity for a free account with a normalized monthly-only window
- **THEN** the free account contributes capacity to the 30d monthly window
- **AND** the free account contributes zero 7d quota capacity

### Requirement: Weekly semantics are not inferred from the primary slot alone

The system SHALL NOT infer weekly secondary semantics solely because a primary-slot payload reports `limit_window_seconds == 604800`.

#### Scenario: Primary-slot weekly duration does not trigger implicit secondary mapping
- **WHEN** a payload includes a primary-slot window whose `limit_window_seconds` is `604800`
- **THEN** downstream interpretation is determined by the normalization rules for that account shape
- **AND** the system does not automatically treat that primary-slot payload as a secondary weekly window only because of that duration

### Requirement: Background usage refresh is staggered across accounts

Background usage refresh MUST distribute account refresh attempts across the fixed 60-second usage refresh interval (`USAGE_REFRESH_INTERVAL_SECONDS` in `app/core/usage/refresh_policy.py`, which also derives the 180-second usage freshness horizon) instead of refreshing every eligible account in one burst. Background usage refresh MUST always run; the request-path refreshes (account import, post-`usage_limit_reached` request refresh) MUST NOT be gated by an operator switch, and `CODEX_LB_USAGE_REFRESH_ENABLED` / `CODEX_LB_USAGE_REFRESH_INTERVAL_SECONDS` are removed settings that startup reports and ignores. Each scheduler slice MUST attempt at most one eligible account. Over a full cycle, all eligible accounts SHOULD be considered once.

Each slice MUST select its account before reading usage history and MUST scope its latest-usage lookups, updater input, warm-up candidate evaluation, and recoverable-status evaluation to that selected account. The scheduler MAY retain the full eligible account roster only to choose the deterministic rotation and calculate staggered warm-up phases; that roster MUST NOT cause usage-history reads, upstream refresh attempts, warm-up sends, or status mutations for an unrelated account in the slice. A selected-account refresh failure MUST NOT trigger same-slice fallback to another account. Database sessions used to load scheduler state MUST close before upstream network I/O begins, and concurrent follow-up work MUST NOT share an `AsyncSession`.

#### Scenario: Scheduler refreshes one account per slice

- **GIVEN** two active accounts are eligible for usage refresh
- **WHEN** the scheduler runs consecutive refresh slices
- **THEN** the first slice attempts one account
- **AND** the second slice attempts the other account
- **AND** cache invalidation for usage-derived routing state runs at the cycle boundary

#### Scenario: Unrefreshable accounts are skipped by scheduler rotation

- **GIVEN** one account is active
- **AND** one account is deactivated
- **AND** one account requires re-authentication
- **WHEN** the scheduler builds the refresh rotation
- **THEN** only the active account is considered

#### Scenario: Selected slot scopes usage history and follow-up work

- **GIVEN** two eligible accounts have stored primary, secondary, and monthly usage
- **AND** the first account is selected for the current scheduler slice
- **WHEN** the scheduler reads before/after usage and evaluates warm-up and recoverable status
- **THEN** every usage-history lookup is filtered to the first account
- **AND** only the first account is passed to usage refresh, warm-up candidate evaluation, and recoverable-status evaluation
- **AND** the second account cannot be mutated or contacted during that slice

#### Scenario: Warm-up phase cohort does not widen evaluation scope

- **GIVEN** multiple warm-up-enabled accounts participate in staggered-idle phase calculation
- **AND** one account is selected for the current usage-refresh slice
- **WHEN** refreshed usage is evaluated for warm-up
- **THEN** the phase calculation retains the eligible fleet cohort
- **AND** only the selected account can create a warm-up attempt or send warm-up traffic

#### Scenario: Selected-account failure does not fail over within the slice

- **GIVEN** two accounts are eligible for scheduler rotation
- **AND** the first account is selected
- **WHEN** that account's usage refresh fails
- **THEN** the scheduler does not attempt the second account in the same slice
- **AND** the second account remains eligible for its normal later slice

#### Scenario: Scheduler session closes before selected-account network work

- **GIVEN** the scheduler loaded the account roster and selected account usage
- **WHEN** the selected account's upstream refresh starts
- **THEN** the scheduler read session is already closed
- **AND** any concurrent warm-up follow-up owns an independent database session

### Requirement: Usage refresh trusts recognized paid-plan transitions without workspace identity

Usage refresh MUST persist a stored account's `plan_type` change when
a usage payload that omits a `workspace_id` reports a recognized paid plan and
the stored plan is either `free` or another recognized paid plan (for example,
an upgrade from `free` to `plus` or from `plus` to `pro`). Because the usage
payload carries no independent account identifier and is fetched per-account
token, these transitions MUST be treated as legitimate plan changes rather than
account-slot identity mismatches. This requirement applies to scheduled usage
refresh and the forced refresh performed after an operator's Force probe.

A workspace-less usage payload that reports a recognized paid plan MUST be
trusted on its first observation. A workspace-less usage payload that reports
`free` for an account whose stored plan is a recognized paid plan MUST NOT be
applied on a single observation, and MUST be applied once a second consecutive
workspace-less refresh of the same account reports `free`, as specified in
"Usage refresh confirms a workspace-less downgrade to Free before persisting it".

A workspace-less usage payload MUST still be rejected outright, leaving the
stored plan unchanged and with no confirmation path, when it reports an
unrecognized plan that differs from the stored plan, since that remains the
signature of a degraded or wrong-identity usage response. A usage payload whose
`workspace_id` differs from the workspace the account is bound to MUST continue
to be rejected as a slot mismatch.

#### Scenario: Plus to Pro upgrade without a workspace is persisted

- **GIVEN** an active account with stored `plan_type` `plus` and no `workspace_id`
- **WHEN** background usage refresh returns a payload with `plan_type` `pro` and no `workspace_id`
- **THEN** the account's stored `plan_type` becomes `pro` and the usage sample is written

#### Scenario: Force probe persists a Free to Plus upgrade

- **GIVEN** an active account with stored `plan_type` `free` and no `workspace_id`
- **WHEN** Force probe refreshes usage and the payload reports `plan_type` `plus`
- **THEN** the account's stored `plan_type` becomes `plus` without reauthentication

#### Scenario: Free downgrade without a workspace is rejected

- **GIVEN** an active account with stored `plan_type` `business` and no `workspace_id`
- **WHEN** background usage refresh returns a payload with `plan_type` `free` and no `workspace_id`
- **THEN** the account's stored `plan_type` stays `business` and no usage mutation is applied

#### Scenario: Unrecognized workspace-less plan is rejected without confirmation

- **GIVEN** an active account with stored `plan_type` `business` and no `workspace_id`
- **WHEN** background usage refresh repeatedly returns payloads with an unrecognized `plan_type` and no `workspace_id`
- **THEN** the account's stored `plan_type` stays `business` for every observation and no usage mutation is applied

#### Scenario: Conflicting workspace identity is rejected

- **GIVEN** an active account bound to `workspace_id` `ws_team`
- **WHEN** background usage refresh returns a payload whose `workspace_id` is `ws_other`
- **THEN** the account is left unchanged and no usage mutation is applied

### Requirement: Codex usage exposes reset-credit availability

codex-lb SHALL include upstream reset-credit availability on Codex usage
responses when ChatGPT usage identity validation returns earned usage limit
reset credits, without altering aggregate usage-window semantics.

#### Scenario: Usage response carries reset credits

- **GIVEN** a registered active `chatgpt-account-id`
- **AND** upstream `/wham/usage` returns `rate_limit_reset_credits.available_count`
- **WHEN** the caller requests `/api/codex/usage` with a ChatGPT bearer token
- **THEN** codex-lb returns a successful Codex usage payload
- **AND** the top-level `rate_limit_reset_credits.available_count` equals the upstream value

### Requirement: Codex usage can consume upstream reset credits

codex-lb SHALL expose a Codex-compatible endpoint for consuming one upstream
usage limit reset credit. The endpoint SHALL require ChatGPT caller identity,
forward the caller's bearer token and `chatgpt-account-id`, preserve the
caller-provided `redeem_request_id`, and return the upstream consume outcome.

#### Scenario: Reset credit consume succeeds

- **GIVEN** a registered active `chatgpt-account-id`
- **AND** upstream reset-credit consume returns `code: reset`
- **WHEN** the caller posts to `/api/codex/rate-limit-reset-credits/consume` with `redeem_request_id`
- **THEN** codex-lb returns `code: reset`
- **AND** codex-lb force-refreshes the matching account usage snapshot
- **AND** the force-refresh runs even when background usage refresh scheduling is disabled

#### Scenario: API-key caller cannot consume ChatGPT reset credits

- **GIVEN** a codex-lb API key caller without ChatGPT caller identity
- **WHEN** the caller posts to `/api/codex/rate-limit-reset-credits/consume`
- **THEN** codex-lb rejects the request as unauthenticated for ChatGPT reset credits

#### Scenario: Empty redemption id is rejected

- **GIVEN** a registered active `chatgpt-account-id`
- **WHEN** the caller posts to `/api/codex/rate-limit-reset-credits/consume` with an empty `redeem_request_id`
- **THEN** codex-lb rejects the request without forwarding it upstream

### Requirement: Account details expose reset-credit availability

codex-lb SHALL expose upstream usage limit reset-credit availability for a
selected dashboard account without creating local reset-credit accounting.

#### Scenario: Dashboard account detail shows reset credits

- **GIVEN** a registered active account with a `chatgpt-account-id`
- **AND** upstream `/wham/usage` returns `rate_limit_reset_credits.available_count`
- **WHEN** the dashboard requests the account's reset-credit summary
- **THEN** codex-lb returns the selected account id
- **AND** `rate_limit_reset_credits.available_count` equals the upstream value

### Requirement: Dashboard account details can consume reset credits

codex-lb SHALL expose a dashboard write-authorized endpoint for consuming one
upstream usage limit reset credit for a selected account. The endpoint SHALL use
the selected account's stored ChatGPT access token and `chatgpt-account-id`,
generate a non-empty `redeem_request_id`, return the upstream consume outcome,
and force-refresh the matching account usage snapshot after successful or
idempotently successful consume.

#### Scenario: Dashboard reset credit consume succeeds

- **GIVEN** a registered active dashboard account with a `chatgpt-account-id`
- **AND** upstream reset-credit consume returns `code: reset`
- **WHEN** the dashboard posts to the selected account reset-credit consume endpoint
- **THEN** codex-lb forwards a non-empty `redeem_request_id` upstream
- **AND** codex-lb returns `code: reset`
- **AND** codex-lb force-refreshes the matching account usage snapshot
- **AND** the force-refresh runs even when background usage refresh scheduling is disabled

#### Scenario: Read-only dashboard cannot consume reset credits

- **GIVEN** a read-only dashboard session
- **WHEN** the dashboard posts to the selected account reset-credit consume endpoint
- **THEN** codex-lb rejects the request without consuming a reset credit

### Requirement: Usage refresh is account-slot scoped

Usage refresh MUST write usage and change account status only for the credential slot being refreshed. It MUST NOT apply a payload that proves a different workspace identity to the target account. Workspace-less payloads that report a recognized paid-plan transition are governed by the paid-plan transition requirement and MUST NOT be treated as slot mismatches.

#### Scenario: Mismatched workspace payload is ignored

- **GIVEN** an account has stored workspace identity
- **WHEN** usage refresh receives a payload for a different workspace
- **THEN** no usage rows are written for the account
- **AND** the account status, plan type, workspace metadata, and seat type are not changed

#### Scenario: Unknown workspace plan mismatch is non-destructive

- **GIVEN** an account has no stored workspace identity
- **WHEN** usage refresh receives a payload whose plan type is `free` or unrecognized and conflicts with the stored non-unknown plan
- **THEN** no usage rows are written for the account
- **AND** the account status and plan type are not changed

### Requirement: Proactive active account credential refresh

Codex-LB SHALL periodically refresh account credentials in the background when an account's last refresh is older than a configured maximum age. Accounts with status `active` or `paused` SHALL be eligible for proactive credential refresh; accounts with status `reauth_required` or `deactivated` SHALL NOT be selected. Proactive credential refresh MUST NOT change a paused account's status or routing eligibility: a paused account remains in `paused` status and excluded from request routing regardless of refresh outcome, including after a permanent refresh failure. The proactive refresh scheduler SHALL be enabled by default with zero required configuration. Whether a refresh pass runs SHALL be decided by the dashboard setting `auth_guardian_enabled` (a nullable `dashboard_settings` column; NULL inherits the deprecated `CODEX_LB_AUTH_GUARDIAN_ENABLED` environment variable, then the default `true`), exposed with provenance on `GET`/`PUT /api/settings`. The scheduler loop SHALL always start; each refresh pass SHALL read the effective value from the dashboard-settings snapshot at the start of the pass and SHALL skip the pass while it is `false`, so a change made in the dashboard applies on the next pass on every replica without a restart. The multi-replica leader guard remains a precondition for any refresh work.

#### Scenario: Idle active account becomes stale

- **GIVEN** an account has status `active`
- **AND** its `last_refresh` is older than the configured Auth Guardian max age
- **WHEN** Auth Guardian runs on the elected leader
- **THEN** Codex-LB force-refreshes that account without requiring request traffic to select it first

#### Scenario: Idle paused account keeps its refresh token alive

- **GIVEN** an account has status `paused`
- **AND** its `last_refresh` is older than the configured Auth Guardian max age
- **WHEN** Auth Guardian runs on the elected leader
- **THEN** Codex-LB force-refreshes that account's credentials
- **AND** the account's status remains `paused`
- **AND** the account remains excluded from request routing

#### Scenario: Idle paused account stays paused on permanent refresh failure

- **GIVEN** an account has status `paused`
- **AND** its `last_refresh` is older than the configured Auth Guardian max age
- **WHEN** Auth Guardian runs on the elected leader and refresh fails permanently
- **THEN** the account's status remains `paused` without recording a permanent deactivation reason
- **AND** the account remains excluded from request routing

#### Scenario: Known-bad credentials are not refreshed

- **GIVEN** an account has status `reauth_required` or `deactivated`
- **AND** its `last_refresh` is older than the configured Auth Guardian max age
- **WHEN** Auth Guardian selects refresh candidates
- **THEN** the account is not selected

#### Scenario: Guardian runs on a default install

- **GIVEN** a single-replica deployment with no `CODEX_LB_AUTH_GUARDIAN_*` configuration and no dashboard value for `auth_guardian_enabled`
- **WHEN** the Auth Guardian scheduler is built
- **THEN** the scheduler is enabled and its passes run

#### Scenario: Dashboard pause applies on the next pass without a restart

- **GIVEN** the scheduler was started with `auth_guardian_enabled` effectively `true`
- **WHEN** an operator sets `auth_guardian_enabled` to `false` in the dashboard
- **THEN** the next refresh pass skips without refreshing any account
- **AND** when the operator sets it back to `true` (or clears it so the inherited `true` applies) the pass after that refreshes stale accounts again
- **AND** no replica was restarted

#### Scenario: Environment alias applies only while the dashboard value is unset

- **GIVEN** `CODEX_LB_AUTH_GUARDIAN_ENABLED=false` and no dashboard value
- **WHEN** an operator sets `auth_guardian_enabled` to `true` in the dashboard
- **THEN** refresh passes run and `provenance.auth_guardian_enabled.source` is `dashboard`
- **AND** clearing the dashboard value returns to the environment value (`source` `env`)

### Requirement: Auth Guardian bounded and safe execution

Auth Guardian SHALL bound each run by configured batch size and concurrency, add jitter/backoff, and avoid logging token material.

#### Scenario: Refresh fails for one account

- **GIVEN** Auth Guardian attempts to refresh an active account
- **WHEN** refresh fails
- **THEN** Auth Guardian records per-account backoff
- **AND** later accounts in the batch are still eligible to run
- **AND** logs do not contain token material

### Requirement: Multi-replica leader guard

Auth Guardian SHALL use the existing leader-election mechanism so only the elected replica performs proactive refresh work. When leader election is disabled, the guardian MUST detect multi-replica operation dynamically from live bridge ring membership (members with a heartbeat within the staleness threshold) in addition to the static instance ring, MUST skip the refresh pass when more than one live replica is detected, and MUST log a warning identifying the leader-election setting. The dashboard setting `auth_guardian_enabled` MUST NOT override this gate: with a static instance ring of more than one member and leader election disabled, every pass skips whatever the dashboard value is, and `GET /api/settings` SHALL report `auth_guardian_blocked_by_topology` as `true` so the dashboard can show why the guardian is idle.

#### Scenario: Replica is not leader

- **GIVEN** leader election is enabled
- **AND** the current replica does not acquire leadership
- **WHEN** Auth Guardian wakes
- **THEN** the scheduler skips refresh work for that pass

#### Scenario: Dynamically registered replicas without leader election

- **GIVEN** two replicas registered in `bridge_ring_members` with live heartbeats
- **AND** the static instance ring is empty
- **AND** leader election is disabled
- **WHEN** an Auth Guardian tick runs on either replica
- **THEN** the guardian performs no refresh work
- **AND** logs a warning identifying the leader-election setting

#### Scenario: Dashboard cannot enable the guardian in a multi-replica ring without leader election

- **GIVEN** a static instance ring of two members and leader election disabled
- **AND** `auth_guardian_enabled` is `true` in the dashboard
- **WHEN** an Auth Guardian tick runs
- **THEN** the guardian performs no refresh work and logs a warning identifying the leader-election setting
- **AND** `GET /api/settings` reports `auth_guardian_blocked_by_topology` as `true` while the effective `auth_guardian_enabled` stays `true`

### Requirement: Aggregated rate-limit surfaces expire elapsed windows

Aggregated downstream rate-limit surfaces — the pooled `x-codex-{window}-*` response headers and the rate-limit status payload — SHALL treat a usage row whose `reset_at` has elapsed as a reset window (`0%` used, no reset timestamp) when computing pooled summaries and availability. These surfaces SHALL NOT report `limit_reached` from elapsed samples alone.

#### Scenario: Elapsed primary rows stop freezing pooled headers

- **GIVEN** upstream stopped reporting a primary window and every stored primary row has an elapsed `reset_at`
- **WHEN** pooled rate-limit headers are computed
- **THEN** the pooled primary used percentage reflects the expired rows as `0%`
- **AND** no elapsed reset timestamp is emitted for the primary window

#### Scenario: Elapsed samples do not report limit_reached

- **GIVEN** every account's stored primary row reports `100%` used with an elapsed `reset_at`
- **AND** fresh secondary rows report usage below `100%`
- **WHEN** the rate-limit status payload is computed
- **THEN** `limit_reached` is false
- **AND** the primary window is omitted from the payload instead of advertising the elapsed reset

### Requirement: Cross-replica token refresh serialization

Before any upstream OAuth token exchange for an account, the system MUST acquire that account's row in `account_refresh_claims` via a conditional upsert that succeeds only when no unexpired claim by another claimant exists; the upsert MUST be atomic on both PostgreSQL (ON CONFLICT row lock) and SQLite (single-writer lock). After acquiring, the system MUST re-read the account's refresh-token material fresh from the database (bypassing session identity caches) and MUST skip the upstream exchange when the material has rotated since the refresh was requested, adopting the stored tokens instead. Claims MUST carry an expiry covering all work performed under the claim (TTL at least the refresh-admission wait timeout plus twice the refresh HTTP timeout, because the claim is held across the admission wait and the OAuth exchange) so a crashed claimant cannot block refresh indefinitely while a healthy claimant cannot lose its claim mid-work, MUST be released after the refreshed tokens are persisted, and MUST NOT be held as an open database transaction or lock across upstream network I/O. The claim expiry — BOTH the stored `claim_expires_at` AND the takeover predicate that treats an existing claim as expired — MUST be evaluated on the DATABASE server clock (`clock_timestamp()`/`now()` on PostgreSQL; in-statement `strftime(..., 'now')` on SQLite), never against a replica-local Python wall-clock instant captured before the statement executes, so inter-replica clock skew can never let one replica treat another replica's still-live claim as expired and steal it (which would let two replicas exchange the same single-use refresh token concurrently). This mirrors the clock-domain guarantee of the scheduler leader election. The claim TTL is not operator-configurable: it is the fixed helper `max(30 s, admission wait + 2 x refresh HTTP timeout)` in `app/modules/accounts/auth_manager.py` (30 s with the fixed 10 s admission wait and 8 s refresh timeout), so it always satisfies the floor by construction, and `CODEX_LB_TOKEN_REFRESH_CLAIM_TTL_SECONDS` is a removed setting that startup reports and ignores. The claimant identity MUST remain unique per OS process even when the configured instance id exceeds the stored column width (truncate the instance-id portion, never the per-process suffix). The per-process suffix MUST be derived per OS process and resolved at claim-build time (for example incorporating `os.getpid()`), never frozen at module import: in pre-fork/multi-worker deployments a module imported before the fork boundary MUST NOT hand every forked child an identical suffix, so two sibling workers sharing one instance id build DISTINCT claimant identities (and thus distinct `claimed_by` values) rather than both satisfying the re-entrant claim upsert and refreshing the single-use token concurrently. The suffix MUST also remain stable across repeated calls within a single process so genuine same-process re-entrant claims still match. The same fork-safety MUST hold for the coordinator that composes claims: a process-default/auto-derived claimant identity MUST NOT be frozen when the coordinator is constructed (the process-default coordinator is commonly built during preload/startup, before a pre-fork server forks its workers, and a frozen identity would be inherited identically by every child). It MUST instead be resolved per OS process at use time so two forked children build DISTINCT claimant identities; a claimant identity that a caller explicitly injects MUST remain stable and unchanged (including across a fork), and repeated reads within one process MUST stay stable.

After acquiring the claim and re-reading the account fresh, and BEFORE starting a new upstream exchange, the system MUST honor a TERMINAL account status committed by a prior claim holder. When the fresh row's refresh-token fingerprint is UNCHANGED from the material the refresh was requested with (so no peer rotation repaired it) AND the fresh row's status is terminal (`REAUTH_REQUIRED` or `DEACTIVATED`) — for example a prior holder that hit a permanent `invalid_grant`, or the safe-terminal persist-conflict path that flags `REAUTH_REQUIRED` while leaving the consumed token stored — the system MUST NOT re-exchange that unchanged consumed/dead token; it MUST instead surface the terminal state as a PERMANENT refresh failure (fail closed), so a waiter that wins the released claim cannot blindly retry the consumed token and generate another permanent failure for an account a peer already removed from rotation. This decision MUST use the FRESH re-read status and fingerprint, never the stale selection snapshot, and MUST compose with the adopt-vs-exchange logic so that a CHANGED fingerprint (a peer genuinely re-authenticated/rotated and repaired the account) still causes the system to ADOPT the rotated stored tokens and proceed rather than treating a repaired account as terminal.

The claim release runs after the token update has been persisted (in a cleanup/`finally` path). A failure of the release itself (a transient DB error such as a SQLite lock past the busy timeout or a dropped Postgres connection) MUST NOT mask an otherwise successful refresh: the release MUST be retried briefly and then logged and suppressed, never propagated over a successful `_perform_refresh`/adoption return value, because the committed rotation is already durable and the stale claim harmlessly expires by its TTL. Suppression MUST be scoped to the release operation's own errors only: an exception raised by the refresh body itself MUST still propagate unchanged.

Claim ownership MUST be per-refresh, not process-wide: the stored claim identity MUST combine the claimant (replica/process) identity with a per-refresh owner token derived from the refresh-token material being exchanged (its fingerprint). The re-entrant same-owner takeover that lets a crashed refresh reclaim its own live claim MUST match only when BOTH the claimant AND the owner token are identical; a release MUST delete only the exact composed claim. Consequently, when two refreshes for the same account run in one process with different token fingerprints (for example a re-auth/import lands while an older forced refresh is still in flight), the second refresh MUST contend for the claim (wait until the first releases or the claim expires) rather than re-entering the first refresh's live claim, and neither refresh's release MAY delete the other's claim. The composed claim identity MUST fit the stored column width without truncating either the per-process suffix or the owner token.

After a successful upstream exchange, the system MUST persist the newly issued tokens with a compare-and-set conditioned on the refresh-token ciphertext observed in the immediately-preceding read. There MUST be NO unconditional token write anywhere in the persistence path: EVERY persist — including the final/exhaustion persist — MUST be a compare-and-set guarded on that observed ciphertext (`WHERE refresh_token_encrypted == :observed`). Because that comparison is atomic in the database, there is no read→write gap: if anything changed the row after the read (a non-deterministic re-encryption of the same plaintext OR a genuine peer rotation) the guarded write MISSES and clobbers nothing.

When that compare-and-set misses, the system MUST NOT assume any ciphertext change is a newer rotation: it MUST decide on the DECRYPTED refresh-token PLAINTEXT, never on the non-deterministic ciphertext (a concurrent re-authentication or import can re-encrypt the same plaintext to different bytes). It MUST re-read and compare the freshly observed stored plaintext against the plaintext this attempt exchanged FROM: (i) when the stored material is a genuinely different refresh token a peer rotated, so the system MUST adopt the stored row without persisting its own result and MUST NOT overwrite it; (ii) when the stored material is the same plaintext merely re-encrypted, the system MUST retry the ciphertext-guarded compare-and-set against the freshly observed ciphertext (bounded) so its own single-use rotation is persisted rather than discarded — it MUST NOT give up while the consumed token is still what is stored; (iii) only when the stored plaintext cannot be decrypted/compared MUST the system raise a transient (non-permanent) refresh error that is not recorded in the permanent-failure cooldown.

When the bounded guarded retries are exhausted without ever landing (a sustained same-plaintext re-encryption storm the system cannot win an atomic compare-and-set window against, with no genuinely different peer rotation observed) — OR the claim/caller deadline cut the retry loop mid-storm — the system MUST NOT immediately raise a transient error and drop the freshly rotated single-use token. It MUST first run a DEDICATED, small, bounded final-persist retry loop (a few guarded compare-and-set attempts with tiny backoff) that is DELIBERATELY SEPARATE from the claim/caller deadline: persisting a valid rotated token is worth a few extra milliseconds over budget, because giving up strands the account holding the already-consumed token. Each dedicated attempt is still a ciphertext-guarded compare-and-set keyed on the freshly re-read ciphertext (adopt a genuinely different peer plaintext, retry a same-plaintext re-encryption against the newly observed ciphertext); because any ciphertext change means a writer committed and no realistic writer re-encrypts the same consumed token in a tight loop, this lands within a couple of attempts in every realistic case. Only if those dedicated final retries are ALL exhausted while the stored material stays the already-consumed token (a truly pathological same-plaintext storm, or undecryptable stored material) does the system reach a SAFE TERMINAL OUTCOME: it MUST NOT surface a bare transient `token_persist_conflict` that releases the claim and lets a later blind retry re-exchange the still-stored consumed token into an `invalid_grant`/reauth PERMANENT knockout of an otherwise-healthy account. It MUST instead FAIL CLOSED by flagging the account `REAUTH_REQUIRED` through the SAME ciphertext-guarded status compare-and-set (keyed on the last-observed ciphertext), so the dead stored token is explicitly surfaced to operators (a recoverable, operator-visible state — the database genuinely holds a dead token) rather than left silently holding a consumed token that a blind retry would knock out; a genuine peer rotation that lands in the guard window is still ADOPTED (never clobbered), and only if even that guarded status write keeps missing on unchanged material through its own bounded budget MAY the system fall back to the transient (non-permanent) `token_persist_conflict` as the last resort (kept out of the permanent-failure cooldown). The system MUST NOT fall back to an unconditional write at any point.

Removing the unconditional write resolves — structurally, not by picking a side — the long-standing tension between never dropping the freshly rotated token and never clobbering a genuine peer rotation: (A) the freshly rotated token is not dropped, because when the stored plaintext is confirmed to be the same consumed token the system keeps pushing its new token in via the guarded retry (including the dedicated final-persist retries) rather than giving up; and (B) a genuine peer rotation is never clobbered, because every write is guarded, so a rotation that lands in the former read→write gap now simply causes a miss and is ADOPTED on re-read. The dedicated final-persist retries close the irreducible trilemma corner (never-clobber vs never-drop vs bounded-time) in every realistic case; the only residual outcome in the truly pathological corner is the SAFE TERMINAL `REAUTH_REQUIRED` flag (recoverable, never a permanent knockout, never a clobber), with the transient `token_persist_conflict` demoted to a last resort behind even the guarded status write.

#### Scenario: Two replicas force-refresh the same account concurrently

- **GIVEN** two replicas hold the same refresh-token material for one account
- **WHEN** both trigger a forced token refresh concurrently (for example after a shared upstream 401)
- **THEN** exactly one upstream token exchange occurs
- **AND** the account remains `active`
- **AND** both replicas end up with the rotated token material
- **AND** the account's sticky sessions and bridge sessions are untouched

#### Scenario: Claimant crashes mid-refresh

- **GIVEN** a replica acquired the refresh claim for an account and crashed before releasing it
- **WHEN** another replica attempts to refresh the account after the claim TTL has elapsed
- **THEN** the claim acquisition succeeds and the refresh proceeds

#### Scenario: Timeout-only config predating the claim TTL setting still boots

- **GIVEN** a deployment whose environment still sets `CODEX_LB_TOKEN_REFRESH_CLAIM_TTL_SECONDS`, `CODEX_LB_TOKEN_REFRESH_TIMEOUT_SECONDS` or `CODEX_LB_PROXY_ADMISSION_WAIT_TIMEOUT_SECONDS` to any value
- **WHEN** settings are constructed and a replica later acquires a refresh claim
- **THEN** construction succeeds (the values are ignored and startup logs the removed-setting warning once; nothing is rejected)
- **AND** the claim TTL is the fixed 30 s (`max(30 s, 10 s admission wait + 2 x 8 s refresh timeout)`), which covers the admission wait plus twice the refresh timeout

#### Scenario: Two refreshes in one process with different fingerprints contend

- **GIVEN** a refresh for an account is in flight in a process, holding the account's claim under one refresh-token fingerprint
- **WHEN** a second refresh for the same account starts in the same process with a different refresh-token fingerprint (for example after a re-auth/import)
- **THEN** the second refresh does NOT re-enter the live claim and instead contends (waits until the first releases or the claim expires)
- **AND** releasing either refresh's claim does not delete the other refresh's claim

#### Scenario: Process-default coordinator built before a pre-fork boundary

- **GIVEN** the process-default refresh-claim coordinator is constructed during preload/startup (before a pre-fork server forks its workers)
- **WHEN** two forked children each read their coordinator's claimant identity for the same account and refresh-token owner
- **THEN** each child yields a DISTINCT claimant identity and a distinct composed `claimed_by` (the auto-derived identity is resolved per OS process, never frozen at construction)
- **AND** a claimant identity explicitly injected by a caller stays unchanged across the fork
- **AND** repeated reads within one process return the same claimant identity

#### Scenario: Claim release failure does not mask a successful refresh

- **GIVEN** a replica won the refresh claim, completed the upstream exchange, and persisted the rotated tokens
- **WHEN** releasing the claim in the cleanup path raises a transient DB error (for example a SQLite lock past the busy timeout or a dropped Postgres connection)
- **THEN** the release is retried briefly and then logged and suppressed
- **AND** the caller still receives the successfully refreshed account (the release error never replaces the return value)
- **AND** the stale claim is left to expire by its TTL

#### Scenario: Claim release failure does not swallow a refresh-body error

- **GIVEN** a replica won the refresh claim and its upstream exchange raised a refresh error
- **WHEN** releasing the claim in the cleanup path also raises a transient DB error
- **THEN** the original refresh-body error propagates to the caller unchanged (the release error is suppressed, not the body error)

#### Scenario: Winner adopts a rotation that landed before its claim

- **GIVEN** a replica acquires the refresh claim for an account
- **AND** the freshly re-read refresh-token material differs from the material the refresh was requested with
- **WHEN** the replica proceeds
- **THEN** it returns the stored tokens without any upstream token exchange

#### Scenario: Waiter honors a prior holder's terminal status on an unchanged token

- **GIVEN** a prior claim holder finished by committing a terminal status (`REAUTH_REQUIRED` from a permanent `invalid_grant`, or the safe-terminal persist-conflict path) WITHOUT rotating `refresh_token_encrypted`, then released the claim
- **AND** a waiter subsequently wins the released claim with a stale snapshot of the same refresh token
- **WHEN** the waiter re-reads the account fresh and finds the refresh-token fingerprint UNCHANGED and the status terminal
- **THEN** it does NOT run a second upstream exchange of the consumed/dead token
- **AND** it surfaces the terminal state as a PERMANENT (non-transport) refresh failure, failing closed
- **AND** the account remains `REAUTH_REQUIRED` and the stored token is unchanged

#### Scenario: Waiter adopts a peer rotation that repaired a terminal account

- **GIVEN** a prior claim holder flagged the account `REAUTH_REQUIRED` on the old token
- **AND** a peer then genuinely re-authenticated, rotating `refresh_token_encrypted` (fingerprint changed) and clearing the status
- **WHEN** a waiter wins the claim, re-reads the account fresh, and finds the refresh-token fingerprint CHANGED
- **THEN** it adopts the peer's rotated stored tokens and proceeds without any upstream exchange
- **AND** it does NOT treat the repaired account as terminal

#### Scenario: Persistence compare-and-set misses on a re-encryption of the same token

- **GIVEN** a replica completed a successful upstream token exchange and holds the newly issued single-use tokens
- **AND** a concurrent re-authentication/import re-encrypted the SAME refresh-token plaintext to different ciphertext, so the persistence compare-and-set misses
- **WHEN** the replica re-reads the stored material and finds its refresh-token fingerprint unchanged from the material it exchanged
- **THEN** it retries the compare-and-set against the freshly observed ciphertext and persists its own newly issued tokens
- **AND** it does not adopt the re-encrypted, already-consumed token

#### Scenario: Persistence compare-and-set stabilizes on the second dedicated final-persist attempt

- **GIVEN** a replica completed a successful upstream token exchange and holds the newly issued single-use tokens
- **AND** the guarded persistence compare-and-set keeps missing on a same-plaintext re-encryption storm through the whole bounded retry budget AND the FIRST dedicated final-persist attempt
- **AND** the ciphertext then STABILIZES so the SECOND dedicated final-persist attempt's guarded compare-and-set (keyed on the last-observed ciphertext) can land
- **WHEN** the replica runs the dedicated final-persist retries (which are separate from the claim/caller deadline)
- **THEN** the second dedicated attempt persists the freshly rotated token and evicts the consumed one
- **AND** NO transient `token_persist_conflict` is raised, the token is not dropped, and the account is NOT flagged `REAUTH_REQUIRED`
- **AND** every attempt was a guarded compare-and-set, so nothing was clobbered

#### Scenario: Persistence compare-and-set never lands on a same-plaintext re-encryption storm

- **GIVEN** a replica completed a successful upstream token exchange and holds the newly issued single-use tokens
- **AND** the guarded persistence compare-and-set keeps missing on a sustained same-plaintext re-encryption storm until BOTH the bounded retry budget AND the dedicated final-persist retries are exhausted, with no genuinely different peer rotation ever observed
- **WHEN** the replica still cannot win an atomic compare-and-set window after the dedicated final-persist retries
- **THEN** it reaches the SAFE TERMINAL OUTCOME: it flags the account `REAUTH_REQUIRED` through the SAME ciphertext-guarded status compare-and-set (keyed on the last-observed ciphertext), so the account is explicitly surfaced for re-auth (recoverable, operator-visible — the database genuinely holds a dead, already-consumed token) rather than left silently holding a consumed token
- **AND** it MUST NOT surface a bare transient `token_persist_conflict` that releases the claim and lets a later blind retry re-exchange the still-stored consumed token into an `invalid_grant`/reauth PERMANENT knockout of the healthy account
- **AND** a genuine peer rotation observed while flagging is still ADOPTED (never clobbered), and only if even the guarded status write keeps missing on unchanged material through its own bounded budget MAY the transient `token_persist_conflict` be raised as a last resort (kept out of the permanent-failure cooldown)
- **AND** it never falls back to an unconditional write, so no write can clobber a rotation that lands in a read→write gap

#### Scenario: Persistence compare-and-set misses on a genuine peer rotation in the read→write gap

- **GIVEN** a replica completed a successful upstream token exchange and holds the newly issued single-use tokens
- **AND** its confirming re-read observed the same refresh-token plaintext it exchanged FROM (only re-encrypted)
- **AND** a genuinely different peer rotation lands AFTER that plaintext-confirming read but BEFORE the persist
- **WHEN** the replica issues its ciphertext-guarded write and it MISSES the peer's ciphertext, then re-reads and decrypts the stored plaintext and finds it is a genuinely different valid token
- **THEN** it adopts the peer's stored tokens without persisting its own result
- **AND** because the write was guarded it clobbered nothing, so the peer's newer valid tokens are never overwritten with the already-consumed material

#### Scenario: Persistence compare-and-set exhausts and the stored plaintext cannot be compared

- **GIVEN** a replica completed a successful upstream token exchange and holds the newly issued single-use tokens
- **AND** the persistence compare-and-set is exhausted and the stored refresh-token material cannot be decrypted for a plaintext comparison
- **WHEN** the replica cannot prove whether the stored material is the same consumed token or a genuine peer rotation
- **THEN** it raises a transient, non-permanent refresh error that is not recorded in the permanent-failure cooldown, so the caller retries the whole refresh once the contention clears rather than risking a clobber

#### Scenario: Persistence compare-and-set misses on a genuine peer rotation

- **GIVEN** a replica completed a successful upstream token exchange
- **AND** a peer committed a genuinely different refresh token, so the persistence compare-and-set misses
- **WHEN** the replica re-reads the stored material and finds its refresh-token fingerprint changed
- **THEN** it adopts the peer's stored tokens without persisting its own result

#### Scenario: Benign claim contention and post-exchange persist conflict are classified distinctly

- **GIVEN** a `RefreshError(code="refresh_claim_timeout", transport_error=True)` (benign: a peer holds the claim, no exchange happened) and a `RefreshError(code="token_persist_conflict", transport_error=True)` (post-exchange: the single-use token was consumed but its rotation could not be persisted)
- **WHEN** the classification predicates evaluate each
- **THEN** `is_refresh_claim_contention` is true ONLY for `refresh_claim_timeout`, `is_refresh_persist_conflict` is true ONLY for `token_persist_conflict`/`status_downgrade_conflict`, and `is_transient_refresh_contention` is true for BOTH
- **AND** a genuine `RefreshError(code="transport_error")` satisfies NONE of the three predicates
- **AND** both categories yield the same external outcome (retryable `upstream_unavailable`, never cached, no account-health penalty), but a post-exchange persist conflict is logged/observed distinctly from benign contention

#### Scenario: Retry after a post-exchange persist conflict re-exchanges rather than reusing the stored token

- **GIVEN** a refresh raised the transient `token_persist_conflict` (its `transport_error=True` keeps it out of the singleflight failure cache)
- **WHEN** the caller retries the refresh
- **THEN** the retry re-runs the WHOLE refresh (re-acquire the claim, fresh re-read, fresh upstream OAuth exchange) rather than reusing a cached result or reusing the possibly-consumed stored token
- **AND** the transient conflict MUST NOT be treated as an immediate permanent knockout without that fresh re-exchange attempt

### Requirement: Refresh claim losers wait bounded and never degrade account status

A process that fails to acquire the refresh claim MUST wait by polling within a bounded deadline (configurable cap, additionally bounded by the caller's refresh timeout budget). Each per-iteration poll sleep MUST be capped to the time remaining before that deadline (the smaller of the configured poll interval and the remaining budget), and when no time remains the loop MUST stop polling and fail fast with the transient claim-timeout error; a shielded refresh task MUST NOT sleep a full poll interval past the caller's deadline, because doing so would overrun the caller budget while still holding its repo session and the inflight singleflight entry that later callers join. When it observes rotated refresh-token material it MUST return the stored tokens without an upstream call. When the deadline elapses it MUST fail with a transient (non-permanent) refresh error that is not recorded in the permanent-failure cooldown, and it MUST NOT write `reauth_required` or `deactivated`, so token-refresh recovery fails over to another account instead of blocking.

When a process DOES win the claim (either immediately or after waiting on a foreign claim that released), and a caller refresh-timeout budget is in effect, the process MUST recompute the remaining budget (the caller's original deadline minus the elapsed wait) before starting the upstream OAuth exchange. Because the singleflight refresh body is shielded from caller cancellation and outlives a cancelled caller, it MUST NOT proceed into the exchange with the caller's ORIGINAL timeout budget still in force after a long wait: it MUST either fail fast with the transient (non-permanent) claim-timeout error when no budget remains, or cap the exchange timeout to the remaining budget, so a claim wait can never be followed by a full-budget exchange that overruns the request deadline and keeps the repo session and singleflight entry pinned past the budget.

The ENTIRE window during which the claim winner holds the cross-replica refresh claim MUST be bounded by the caller's remaining budget (when a budget is in effect), not merely the OAuth HTTP exchange. In particular, before the exchange the claim winner acquires token-refresh admission from the concurrency gate, and that admission acquire MUST be capped by the remaining budget: on a saturated token-refresh admission semaphore the wait for a slot (otherwise up to the configured admission wait timeout) MUST NOT exceed the caller's remaining budget while the claim is held. When the budget is already exhausted at admission time, or the admission wait would elapse it, the winner MUST fail fast with the transient (non-permanent) claim-timeout error (releasing the claim) rather than continuing to wait for a slot. After admission is acquired, the exchange-timeout cap MUST reflect the budget that actually remains (the admission wait counts against the budget), so admission wait plus exchange together cannot exceed the caller's budget and cannot hold the claim — blocking peer replicas — past the request deadline.

The POST-exchange persistence section — the token-persist compare-and-set loop and the permanent-failure status-downgrade compare-and-set loop — also runs while the claim is held, and MUST be bounded by a deadline (the smaller of the claim TTL and the caller's remaining budget), not by the compare-and-set attempt count alone. The FIRST guarded write of each loop MAY always run (the single-use token was already consumed upstream and must be persisted best-effort, and a genuine permanent failure must be recorded best-effort), but the loop MUST NOT keep RETRYING — and thus holding the claim — past that deadline: when the deadline passes mid-persist the system MUST stop and surface the transient (non-permanent) contention error (`token_persist_conflict` for the token persist, `status_downgrade_conflict` for the status downgrade), releasing the claim so the caller retries once contention clears, rather than looping until the attempt budget is exhausted. This keeps the TOTAL claim-hold (poll wait + admission + exchange + persist + release) within the caller budget plus a small fixed release, so a contended database write in the persist tail can never keep the claim held long enough for a peer replica to win the claim and re-exchange the already-consumed single-use refresh token.

The transient cross-replica refresh-contention `RefreshError` codes fall into TWO semantically distinct categories that MUST be classified separately, even though their EXTERNAL outcome is identical (all are `transport_error=True`, non-permanent, never cached in the permanent-failure cooldown, never record an account-health penalty, and fail over where applicable): (1) BENIGN CLAIM CONTENTION — `refresh_claim_timeout` — where a peer replica holds the account's refresh claim and THIS caller NEVER exchanged the token (the account's OAuth credentials are entirely healthy; pure contention); and (2) POST-EXCHANGE PERSIST/STATUS CAS CONFLICT — `token_persist_conflict` and `status_downgrade_conflict` — raised AFTER the upstream OAuth exchange when a guarded write lost a compare-and-set. For `token_persist_conflict` the single-use refresh token was already CONSUMED upstream but its rotation could not be persisted, so the database may still hold the just-consumed token; `status_downgrade_conflict` follows a permanent refresh failure whose guarded REAUTH status write lost a compare-and-set. The system MUST expose a narrow predicate recognizing ONLY category (1) (`is_refresh_claim_contention`), a distinct predicate recognizing ONLY category (2) (`is_refresh_persist_conflict`), and a union predicate recognizing BOTH (`is_transient_refresh_contention`). All proxy failover / skip-penalty paths MUST gate their unpenalized-retryable behavior on the UNION predicate (never on the broad `transport_error` flag), so both categories take the same external path; code that specifically means "a peer holds the claim and we did not exchange" MAY use the narrow predicate. A post-exchange persist/status CAS conflict MUST be logged/observed DISTINCTLY from benign claim contention (it signals a rarer, more-serious internal race worth surfacing in logs/metrics). Because a `token_persist_conflict` is not cached and remains non-permanent, a subsequent retry MUST re-run the WHOLE refresh — a fresh upstream re-exchange — rather than reusing the possibly-consumed stored token; the retry MUST NOT treat the transient conflict as an immediate permanent knockout.

When a proxy stream turn NOT hard-pinned to a required account encounters this transient cross-replica refresh-contention failure (`is_transient_refresh_contention` — ONLY the `refresh_claim_timeout`, `status_downgrade_conflict`, and `token_persist_conflict` codes, NOT the broad `transport_error` flag), the streaming retry loop MUST exclude the affected account and fail over to a different account rather than reselecting the claimed account until attempts are exhausted, WITHOUT recording an account-health penalty (its credentials are healthy; only its refresh claim is held by a peer replica). This claim-contention failover MUST apply to both the proactive freshness check on the first stream attempt (before any upstream 401) and the forced refresh on the post-401 recovery attempt. Before failing over, the loop MUST release the stream lease it already acquired for the skipped account so that account does not continue to consume one of its stream-concurrency slots for a stream that will never open. On this transient-claim failover the loop MUST also record a retryable `upstream_unavailable` stream error (mirroring the transient aiohttp/connect failover and the WebSocket connect loop): when EVERY candidate account hits a transient refresh-claim timeout before the stream opens and attempts are exhausted, the client MUST receive the temporary `upstream_unavailable` (retryable/capacity) condition rather than a misleading generic `no_accounts` response. A GENUINE OAuth transport failure (a `RefreshError` with `code == "transport_error"`) on either the freshness check or the post-401 forced refresh is NOT claim contention: it MUST NOT take this unpenalized failover path but MUST be handled identically to a connect transport failure — recording the account-health penalty via `_handle_stream_error` and gating failover on the message text — so a persistently broken account is pushed into transient backoff instead of being kept healthy and reselected on the next request. On this movable transport-failure failover the loop MUST also release the skipped account's already-acquired stream lease (setting it to `None`) BEFORE the failover `continue`, symmetrically on BOTH the proactive freshness check and the post-401 forced refresh, matching the claim-contention and permanent-failure branches; otherwise the excluded account keeps holding one of its stream-concurrency slots for the entire duration of the replacement stream.

When a proxy stream turn's proactive freshness check or post-401 forced (`force=True`) refresh raises a PERMANENT `RefreshError` (not a transient claim contention), the streaming retry loop MUST mark the account permanently failed (removing it from selection) AND MUST release the account's already-acquired stream lease BEFORE failing over to the next candidate. Marking the account failed removes it from future selection but does not itself free the stream-concurrency slot the lease occupies; because the failover streams on a different account for the remaining request duration, an unreleased lease would keep the dead account's slot held for that entire duration. This lease release MUST apply symmetrically to BOTH the proactive freshness check on the first stream attempt (before any upstream 401) AND the post-401 forced refresh, matching the transient branches' immediate release at failover.

When a proxy stream turn IS hard-pinned to a required account — a session-continuity `previous_response_id` bound to a preferred account or a file-required preferred account, which sets `preferred_account_id` (and, for `previous_response_id`, `require_preferred_account`) — the movable failover above is correctly skipped so the request never crosses accounts (preserving the account-ownership invariant). But the streaming retry loop MUST NOT then fall through to an unconditional reselect that reselects the same pinned account until attempts are exhausted: on a cross-replica refresh-CLAIM-CONTENTION failure (`is_transient_refresh_contention`) for a hard-pinned stream, the loop MUST release the pinned account's already-acquired stream lease (no leaked slot) and MUST surface a retryable `upstream_unavailable` error promptly rather than spinning pointlessly on the held claim and then surfacing a misleading `no_accounts` result. This hard-pinned handling MUST apply symmetrically to BOTH the proactive freshness check on the first stream attempt (before any upstream 401) AND the forced (`force=True`) refresh on the post-401 recovery attempt, so a hard-pinned stream that opens, receives a 401, and then hits a claim-contention timeout on its forced refresh also stays on the owner, releases the lease, and surfaces the retryable `upstream_unavailable` promptly instead of reselecting the same owner until exhaustion. The transient claim contention MUST NOT be recorded as a permanent failure. A GENUINE OAuth transport failure (a `RefreshError` with `code == "transport_error"`, NOT claim contention) on either the freshness check or the post-401 forced refresh MUST NOT take this unpenalized claim-contention path: it MUST be handled identically to a connect transport failure (recording the account-health penalty via `_handle_stream_error`) so a persistently broken account backs off instead of being kept healthy and reselected. This does not apply to a locally verified cross-transport fresh-replay body, which may still move off the failed owner as specified elsewhere.

The WebSocket connect loop MUST apply the same failover for a transient, cross-replica refresh-CLAIM-CONTENTION failure (`is_transient_refresh_contention` — ONLY the `refresh_claim_timeout`, `status_downgrade_conflict`, and `token_persist_conflict` codes, NOT the broad `transport_error` flag) reaching the connect path (on both the proactive freshness check and the post-401 forced refresh): rather than surfacing a bogus 401 `invalid_api_key`, it MUST release the skipped account's already-acquired stream lease, exclude the account, and reselect a healthy account WITHOUT recording an account-health penalty. A GENUINE OAuth transport failure (a `RefreshError` with `code == "transport_error"`, NOT claim contention) on either the freshness check or the post-401 forced refresh MUST NOT take this unpenalized claim-contention path (and MUST NOT surface a terminal 401 `invalid_api_key`): it MUST be treated identically to a connect transport failure — raising a retryable `upstream_unavailable` so the connect loop's normal transport-failure failover/health handling (`_handle_websocket_connect_error`, which records the account-health penalty) applies — so a persistently broken account backs off instead of being kept healthy and reselected. This claim-contention failover MUST be gated only on whether the request is *hard-pinned to a required account* — that is, session-continuity (a `previous_response_id` bound to a preferred account) or a file-required preferred account; it MUST NOT be suppressed merely because a *soft* preferred account is set. In particular, a forced-refresh reconnect auth replay sets the stale account as both the forced-refresh target and the preferred account, but a movable request (no session continuity, no file pin) MUST still exclude the stale account and fail over on a transient transport claim failure. A hard-pinned request MUST stay on its required account (never crossing accounts, never marking a permanent failure), preserving the account-ownership invariant for session-continuity and file-pinned requests; but because the pinned owner's credentials are healthy (its refresh claim is merely held by a peer replica), the connect path MUST NOT surface a terminal 401 `invalid_api_key` for the transient (transport-level / non-permanent) claim failure — it MUST instead release the pinned account's already-acquired stream lease and surface a RETRYABLE `upstream_unavailable` connect failure so the client can retry once the peer replica releases the claim. This hard-pinned handling MUST apply symmetrically to BOTH the proactive freshness check on the connect attempt (before any upstream 401) AND the post-401 forced (`force=True`) refresh recovery attempt. Permanent or non-transport refresh failures keep the terminal 401 `invalid_api_key`. When every account attempt is exhausted by such transient claim failovers, the connect loop MUST emit a proper terminal error to the client (a 503/capacity-style upstream error, not a 401 `invalid_api_key` and not a silent no-op that leaves the client waiting).

The compact-responses path MUST apply the same failover for a transient, cross-replica refresh-CLAIM-CONTENTION failure raised on BOTH its proactive `_ensure_fresh_with_budget` freshness-check preflight AND the post-401 forced (`force=True`) refresh recovery attempt: rather than letting the non-permanent `RefreshError` escape unhandled on the preflight (which surfaces to the client as an unhandled server error) or re-raising the original upstream 401 on the post-401 recovery (which surfaces a misleading `invalid_api_key`), it MUST retain a retryable `upstream_unavailable` error, exclude the account, and reselect a healthy account within the compact account-attempt loop. As on the previsible-unary path, this no-account-health-penalty behavior MUST be gated on the PRECISE claim-contention predicate (`is_transient_refresh_contention`) recognizing ONLY the `refresh_claim_timeout`, `status_downgrade_conflict`, and `token_persist_conflict` codes, and MUST NOT be gated on the broad `transport_error` flag alone. The preflight branch MUST additionally release the selected account's `response_create` lease before failover. Because peer-claim contention is not the account's fault (its credentials are healthy; only its refresh claim is held by another replica), this transient-claim failover MUST NOT record an account-health penalty (it MUST NOT call `record_error` / mark the account unhealthy), matching the streaming and WebSocket paths, which only release and exclude the account. Genuine transport-level failures on the compact path — both a `RefreshError` with `code == "transport_error"` (the OAuth refresh request itself timing out / its upstream connection failing) AND raw aiohttp/connect errors, which are NOT refresh-claim contention — MUST retain their existing account-health accounting: they are handled identically to a connect transport failure (gate failover on the message text and `record_error` via `_handle_stream_error` on the skipped account) so a persistently broken account is pushed into transient backoff instead of being kept healthy and reselected on the next request. When the request is pinned to a preferred account, both claim-contention branches MUST instead surface a retriable upstream-unavailable error on that account rather than crossing to another account. On the HTTP bridge / forwarded compact path the caller passes an `api_key_reservation_override` with `owns_reservation` false, making `compact_responses` responsible for finalizing that API-key reservation; therefore EVERY terminal raise in the preflight (proactive-freshness) exception handler MUST settle the compact API-key usage reservation (release it via `_settle_compact_api_key_usage`) BEFORE raising, symmetrically with the post-401 forced-refresh block. This covers not only BOTH pinned transient-claim branches (preflight and post-401 forced refresh), but ALSO the preflight's genuine-transport-error terminal raises (the non-retryable `_raise_proxy_unavailable` and the pinned-transport `_raise_proxy_unavailable`) AND the preflight's permanent-`RefreshError` re-raise, so a file/previous-response-pinned compact whose refresh fails on the preflight — for claim contention, a genuine OAuth transport error, OR a permanent failure — never leaves the reservation unfinished holding API-key quota. (A movable transport-error failover that `continue`s to the next account correctly does NOT settle, because the reservation is carried to the retry.) When EVERY candidate account hits the transient claim timeout and the account-attempt loop is exhausted, the client MUST receive the retained retryable `upstream_unavailable` error rather than the misleading original 401. A permanent or non-transport refresh failure MUST keep its prior escalation (it propagates to the caller) rather than being reinterpreted as a transient failover.

The previsible-unary failover path (`_ensure_previsible_unary_fresh_with_failover`, which serves movable previsible-unary requests such as thread-goal, codex-control, transcription, and file operations) MUST apply the same failover for a transient, cross-replica refresh-CLAIM-CONTENTION failure raised on its proactive `_ensure_fresh_with_budget` freshness check: it MUST exclude the affected account and fail over to a healthy account. The no-account-health-penalty behavior MUST be gated on a PRECISE claim-contention predicate (`is_transient_refresh_contention`) that recognizes ONLY the cross-replica claim/CAS `RefreshError` codes this change introduces — `refresh_claim_timeout`, `status_downgrade_conflict`, and `token_persist_conflict` — and MUST NOT be gated on the broad `transport_error` flag alone, because `refresh_access_token` also raises `RefreshError(code="transport_error", transport_error=True)` for a GENUINE OAuth transport failure (the OAuth refresh request itself timing out / its upstream connection failing). Because peer-claim contention is not the account's fault (its credentials are healthy; only its refresh claim is held by another replica), this transient-claim failover MUST NOT record an account-health penalty (it MUST NOT call `record_error` / `_handle_stream_error` for the skipped account), matching the streaming, WebSocket, and compact paths. This transient-claim failover is definitionally transient, so it ALWAYS fails over rather than gating on the message text. Genuine transport-level refresh failures on this path — both a `RefreshError` with `code == "transport_error"` AND raw aiohttp/connect errors, which are NOT refresh-claim contention — MUST retain their existing account-health accounting: they gate failover on the message text and `record_error` (via `_handle_stream_error`) the failed account so a persistently broken account is pushed into transient backoff instead of being reselected on the next request. When the request is strict-pinned to a required account, or when every candidate account is exhausted, a claim-contention failure MUST surface a retryable `upstream_unavailable` error WITHOUT recording a health penalty on the last claim-held account (its caller's terminal error handler MUST recognize the claim-contention-derived `upstream_unavailable` and skip the penalty), so pure cross-replica contention never pushes an otherwise-healthy account into backoff; a genuine transport failure under the same strict-pin/exhaustion condition MUST keep its terminal health penalty.

#### Scenario: Previsible-unary freshness-check claim timeout fails over without a health penalty

- **GIVEN** a movable previsible-unary request (for example a thread-goal request, not pinned to a required account) whose first-selected account is stale and needs a proactive refresh
- **AND** that account's refresh claim is held by another replica past the wait cap
- **WHEN** the freshness-check preflight raises the transient, transport-level claim error
- **THEN** the previsible-unary failover loop excludes that account and fails over to a healthy account
- **AND** the client receives a normal response served by the healthy account
- **AND** the excluded (claim-held) account is not penalized with a transient account-health error (`record_error` / `_handle_stream_error` is not called) for the peer-claim contention
- **AND** the transient claim contention is never recorded as a permanent failure

#### Scenario: Previsible-unary exhausts every account on transient claim failovers without penalty

- **GIVEN** a movable previsible-unary request not pinned to a required account
- **AND** every candidate account's refresh claim is held by another replica so its freshness check raises the transient claim error
- **WHEN** the previsible-unary failover loop excludes each account and exhausts its attempts
- **THEN** the client receives a retryable `upstream_unavailable` error rather than a generic `no_accounts` response
- **AND** no account (including the last one attempted) is penalized with a transient account-health error (`record_error` is not called) for the peer-claim contention
- **AND** the transient claim contention is never recorded as a permanent failure

#### Scenario: Previsible-unary genuine transport-error refresh retains its health penalty

- **GIVEN** a movable previsible-unary request (for example a thread-goal request, not pinned to a required account) whose first-selected account is stale and needs a proactive refresh
- **AND** that account's proactive refresh fails with a GENUINE OAuth transport failure — a `RefreshError` with `code == "transport_error"` (the OAuth refresh request itself timed out / its upstream connection failed), NOT cross-replica claim contention
- **WHEN** the freshness-check preflight raises that transport-level `RefreshError`
- **THEN** the previsible-unary failover loop excludes that account and fails over to a healthy account
- **AND** the excluded account IS penalized with a transient account-health error (`record_error` via `_handle_stream_error` is called) so the broken account is pushed into transient backoff instead of being reselected on the next request
- **AND** when the request is strict-pinned to that account (or every candidate is exhausted) the terminal `upstream_unavailable` still records the account-health penalty rather than skipping it as claim contention

#### Scenario: Claim held by another replica past the wait cap

- **GIVEN** an unexpired refresh claim held by another replica
- **WHEN** a refresh waits past the configured wait cap without observing rotated token material
- **THEN** the refresh fails with a transient, non-permanent error
- **AND** the account status is unchanged
- **AND** sticky and bridge sessions are untouched
- **AND** the failure is not cached as a permanent refresh failure

#### Scenario: Winner finishes within the wait cap

- **GIVEN** an unexpired refresh claim held by another replica that completes its token exchange
- **WHEN** the waiting replica observes the rotated refresh-token material within the wait cap
- **THEN** it returns the rotated tokens with zero upstream token exchanges

#### Scenario: Claim wait consumes the caller budget before the exchange

- **GIVEN** a caller refresh-timeout budget and a foreign refresh claim that is held for nearly the whole budget and then releases
- **WHEN** the waiting replica wins the claim after the wait and the material has not rotated
- **THEN** it recomputes the remaining budget before the upstream OAuth exchange
- **AND** it fails fast with the transient (non-permanent) claim-timeout error when no budget remains, rather than starting a full-budget exchange that overruns the request deadline
- **AND** when some budget remains it caps the exchange timeout to that remaining budget

#### Scenario: Admission wait is bounded by the remaining caller budget

- **GIVEN** a caller refresh-timeout budget and a claim winner whose token-refresh admission semaphore is fully saturated (no slot available within the budget)
- **WHEN** the winner tries to acquire token-refresh admission before the upstream OAuth exchange
- **THEN** the admission wait is capped by the remaining budget rather than the full configured admission wait timeout
- **AND** it fails fast with the transient (non-permanent) claim-timeout error and RELEASES the claim within approximately the remaining budget, rather than holding the claim for the full admission timeout and blocking peer replicas

#### Scenario: Claim poll sleep is bounded by the remaining caller budget

- **GIVEN** a caller refresh-timeout budget smaller than the configured poll interval and a live foreign refresh claim that never releases within the budget
- **WHEN** the losing replica polls for the claim to clear
- **THEN** each poll sleep is capped to the smaller of the poll interval and the time remaining before the deadline
- **AND** the loser fails with the transient (non-permanent) claim-timeout error bounded by the caller budget rather than sleeping a full poll interval past the deadline while pinning its repo session and singleflight entry

#### Scenario: Proactive pre-stream claim timeout fails over instead of looping

- **GIVEN** a proxy stream turn whose first-selected account is stale and needs a proactive refresh
- **AND** that account's refresh claim is held by another replica past the wait cap
- **WHEN** the first-attempt freshness check raises the transient claim error before any upstream 401
- **THEN** the streaming retry loop excludes that account and fails over to a healthy account
- **AND** the excluded account's already-acquired stream lease is released before failover
- **AND** the request does not exhaust attempts as `no_accounts` while a healthy alternate exists

#### Scenario: Stream retry exhausts every account on transient claim failovers

- **GIVEN** a proxy stream turn not pinned to a preferred/required account
- **AND** every candidate account's refresh claim is held by another replica so its proactive freshness check raises the transient claim error before the stream opens
- **WHEN** the streaming retry loop excludes each account and exhausts its attempts
- **THEN** the client receives a retryable `upstream_unavailable` error rather than a generic `no_accounts` response
- **AND** the transient claim contention is never recorded as a permanent failure

#### Scenario: Stream retry exhausts every account on post-401 forced-refresh claim failovers

- **GIVEN** a proxy stream turn not pinned to a preferred/required account
- **AND** every candidate account opens far enough to receive an upstream 401, and its subsequent forced (`force=True`) refresh raises the transient claim error because the claim is held by another replica
- **WHEN** the streaming retry loop releases each account's stream lease, excludes it, and exhausts its attempts
- **THEN** the client receives a retryable `upstream_unavailable` error rather than a generic `no_accounts` response
- **AND** the transient claim contention is never recorded as a permanent failure

#### Scenario: Permanent proactive-refresh failure releases the stream lease before failover

- **GIVEN** a movable proxy stream turn whose first-selected account's proactive freshness check raises a PERMANENT `RefreshError`
- **WHEN** the streaming retry loop marks the account permanently failed and fails over
- **THEN** the account's already-acquired stream lease is released BEFORE the failover streams on the replacement account
- **AND** the failed account never serves the stream while a healthy alternate does

#### Scenario: Permanent post-401 forced-refresh failure releases the stream lease before failover

- **GIVEN** a movable proxy stream turn that opens on its account, receives an upstream 401, and whose forced (`force=True`) refresh then raises a PERMANENT `RefreshError`
- **WHEN** the streaming retry loop marks the account permanently failed and fails over
- **THEN** the account's already-acquired stream lease is released BEFORE the failover streams on the replacement account
- **AND** the failed account never serves the replacement stream while a healthy alternate does

#### Scenario: Hard-pinned stream turn stays on its owner account on transient claim timeout

- **GIVEN** a hard-pinned proxy stream turn (a session-continuity `previous_response_id` bound to a preferred account, which sets `preferred_account_id` and `require_preferred_account`)
- **AND** the pinned owner account's refresh claim is held by another replica so its proactive freshness check raises the transient, transport-level claim error before the stream opens
- **WHEN** the streaming retry loop evaluates the transient claim failure for the pinned request
- **THEN** the loop does NOT cross to another account (the account-ownership invariant is preserved)
- **AND** the pinned account's already-acquired stream lease is released (not leaked)
- **AND** the client receives a retryable `upstream_unavailable` error promptly rather than pointless retries that exhaust into a misleading `no_accounts` response
- **AND** the transient claim contention is never recorded as a permanent failure

#### Scenario: Hard-pinned stream turn stays on its owner account on post-401 forced-refresh claim timeout

- **GIVEN** a hard-pinned proxy stream turn (a session-continuity `previous_response_id` bound to a preferred account, which sets `preferred_account_id` and `require_preferred_account`)
- **AND** the pinned owner account's proactive freshness check succeeds so the stream opens, but the upstream returns a 401 and the subsequent forced (`force=True`) refresh raises the transient, transport-level claim error because the claim is held by another replica
- **WHEN** the streaming retry loop evaluates the transient claim failure for the pinned request on the post-401 recovery attempt
- **THEN** the loop does NOT cross to another account (the account-ownership invariant is preserved)
- **AND** the pinned account's already-acquired stream lease is released (not leaked)
- **AND** the client receives a retryable `upstream_unavailable` error promptly rather than reselecting the same owner until attempts exhaust into a misleading `no_accounts` response
- **AND** the transient claim contention is never recorded as a permanent failure

#### Scenario: Stream genuine transport-error refresh retains its health penalty

- **GIVEN** a movable proxy stream turn (not hard-pinned) whose selected account needs a refresh
- **AND** that account's refresh fails with a GENUINE OAuth transport failure — a `RefreshError` with `code == "transport_error"` (the OAuth refresh request itself timed out / its upstream connection failed), NOT cross-replica claim contention
- **WHEN** the streaming retry loop evaluates the failure on either the proactive freshness check or the post-401 forced refresh
- **THEN** the loop records the account-health penalty (`record_error` via `_handle_stream_error`) on the skipped account (unlike a claim-contention timeout, which is not penalized) and fails over to a healthy account
- **AND** the failed account is pushed into transient backoff instead of being kept healthy and reselected on the next request
- **AND** the failed account's already-acquired stream lease is released BEFORE the replacement account streams, so its stream-concurrency slot is not held for the duration of the replacement stream

#### Scenario: WebSocket connect claim timeout fails over instead of 401

- **GIVEN** a WebSocket responses connection whose first-selected account needs a refresh
- **AND** that account's refresh claim is held by another replica past the wait cap
- **WHEN** the connect path raises the transient, transport-level claim error
- **THEN** the connect loop excludes that account and fails over to a healthy account
- **AND** the excluded account's already-acquired stream lease is released before failover
- **AND** the client receives the upstream response rather than a 401 `invalid_api_key`

#### Scenario: Movable forced-refresh reconnect fails over on transient claim timeout

- **GIVEN** a movable WebSocket responses request (no session-continuity `previous_response_id`, no file-required preferred account)
- **AND** a reconnect auth replay has set the stale account as both the forced-refresh target and the (soft) preferred account
- **WHEN** the forced refresh on that account raises the transient, transport-level claim error
- **THEN** the connect loop excludes the stale account and fails over to a healthy account
- **AND** the stale account's already-acquired stream lease is released before failover
- **AND** the transient claim contention is never recorded as a permanent failure

#### Scenario: Hard-pinned WebSocket connect stays on its owner and returns retryable error on freshness-check claim timeout

- **GIVEN** a hard-pinned WebSocket responses request (session-continuity `previous_response_id` bound to a preferred account, which sets `preferred_account_id` and `require_preferred_account`)
- **AND** the pinned owner account's refresh claim is held by another replica so its proactive connect-path freshness check raises the transient, transport-level claim error before the upstream websocket opens
- **WHEN** the connect path evaluates the transient claim failure for the pinned request
- **THEN** the connect loop does NOT cross to another account (the account-ownership invariant is preserved)
- **AND** the pinned account's already-acquired stream lease is released (not leaked)
- **AND** the client receives a RETRYABLE `upstream_unavailable` connect failure rather than a terminal 401 `invalid_api_key`
- **AND** the transient claim contention is never recorded as a permanent failure

#### Scenario: Hard-pinned reconnect stays on its required account and returns retryable error on post-401 forced-refresh claim timeout

- **GIVEN** a hard-pinned WebSocket responses request (session-continuity `previous_response_id` bound to a preferred account, or a file-required preferred account)
- **AND** a reconnect auth replay has set that required account as the forced-refresh target
- **WHEN** the post-401 forced refresh on that account raises the transient, transport-level claim error
- **THEN** the connect loop does NOT cross to another account
- **AND** the pinned account's already-acquired stream lease is released (not leaked)
- **AND** the client receives a RETRYABLE `upstream_unavailable` connect failure rather than a terminal 401 `invalid_api_key`
- **AND** the transient claim contention is never recorded as a permanent failure

#### Scenario: WebSocket connect exhausts every account on transient claim failovers

- **GIVEN** a WebSocket responses connection not pinned to a preferred/required account
- **AND** every account attempt (up to the WebSocket max-account-attempts) raises the transient, transport-level claim error
- **WHEN** the connect loop excludes each account and exhausts its attempts
- **THEN** the client receives a proper terminal error frame (a 503/capacity-style upstream error), not a 401 `invalid_api_key` and not a silent no-op
- **AND** the transient claim contention is never recorded as a permanent failure

#### Scenario: WebSocket genuine transport-error refresh retains its health penalty

- **GIVEN** a WebSocket responses connection whose selected account needs a refresh
- **AND** that account's refresh fails with a GENUINE OAuth transport failure (a `RefreshError` with `code == "transport_error"`), NOT cross-replica claim contention
- **WHEN** the connect path evaluates the failure on either the proactive freshness check or the post-401 forced refresh
- **THEN** the connect path raises a retryable `upstream_unavailable` routed through the connect-error penalty/failover path (`_handle_websocket_connect_error`, which records the account-health penalty) rather than the unpenalized `_WebSocketTransientRefreshFailover` claim-contention path or a terminal 401 `invalid_api_key`
- **AND** the failed account is penalized and the request fails over to a healthy account
- **AND** the genuine transport failure is never recorded as a permanent failure

#### Scenario: Compact freshness-check claim timeout fails over instead of erroring out

- **GIVEN** a compact-responses request whose first-selected account is stale and needs a proactive refresh
- **AND** that account's refresh claim is held by another replica past the wait cap
- **WHEN** the freshness-check preflight raises the transient, transport-level claim error
- **THEN** the compact account-attempt loop releases the account's `response_create` lease, excludes that account, and fails over to a healthy account
- **AND** the client receives a normal compact response rather than an unhandled server error
- **AND** the transient claim contention is never recorded as a permanent failure
- **AND** the excluded account is not penalized with a transient account-health error (`record_error` is not called) for the peer-claim contention

#### Scenario: Compact post-401 forced-refresh claim timeout fails over instead of surfacing 401

- **GIVEN** a compact-responses request not pinned to a preferred account whose selected account returns an upstream 401
- **AND** the post-401 forced (`force=True`) refresh raises the transient, transport-level claim error because the claim is held by another replica
- **WHEN** the compact account-attempt loop retains a retryable `upstream_unavailable`, excludes that account, and fails over to a healthy account
- **THEN** the client receives a normal compact response rather than the misleading original 401
- **AND** the excluded account is not penalized with a transient account-health error (`record_error` is not called) for the peer-claim contention
- **AND** when every candidate account hits the transient claim timeout and attempts are exhausted, the client receives the retryable `upstream_unavailable` error rather than the 401
- **AND** the transient claim contention is never recorded as a permanent failure

#### Scenario: Compact genuine transport-error refresh retains its health penalty

- **GIVEN** a compact-responses request (not pinned) whose selected account needs a refresh
- **AND** that account's refresh fails with a GENUINE OAuth transport failure (a `RefreshError` with `code == "transport_error"`), NOT cross-replica claim contention, on either the freshness-check preflight or the post-401 forced refresh
- **WHEN** the compact account-attempt loop evaluates the failure
- **THEN** it records the account-health penalty (`record_error` via `_handle_stream_error`) on the skipped account (unlike a claim-contention timeout, which is not penalized) and fails over to a healthy account
- **AND** when every candidate account hits the genuine transport failure and attempts are exhausted, the client receives a retryable `upstream_unavailable` error

#### Scenario: Pinned compact refresh-claim timeout settles the API-key reservation before raising

- **GIVEN** a file/previous-response-pinned compact-responses request invoked through the HTTP bridge / forwarded path with an `api_key_reservation_override` and `owns_reservation` false
- **AND** the pinned owner account's refresh claim is held by another replica so its freshness-check preflight (or post-401 forced refresh) raises the transient, transport-level claim error
- **WHEN** the compact account-attempt loop surfaces the retryable `upstream_unavailable` for the pinned request (which cannot cross accounts)
- **THEN** the compact API-key usage reservation is settled (released via `_settle_compact_api_key_usage`) before the error is raised, so it does not leak held API-key quota
- **AND** the client receives a retryable `upstream_unavailable` error rather than an unhandled server error

### Requirement: Refresh-path sibling writes never clobber a peer rotation, and the warmup path honors the claim-contention taxonomy

The no-unconditional-write and no-clobber guarantees MUST hold across the WHOLE write surface reachable on the refresh/`ensure_fresh` hot path, not only inside the three rewritten helpers. This invariant MUST be enforced STRUCTURALLY at the repository (data) layer so no current or future caller can reopen the clobber class:

Refresh-token ciphertext writes MUST be compare-and-set at the repository layer. The accounts repository MUST expose exactly ONE method that writes access/refresh/id token ciphertext (`rotate_tokens`), and that method MUST take a REQUIRED (non-optional) `expected_refresh_token_encrypted` compare-and-set predicate — there MUST be no parameter combination that writes `refresh_token_encrypted` unconditionally. Metadata writes MUST NOT touch token material: the repository MUST expose a separate metadata-only method (`update_account_metadata`) for identity/plan/workspace fields (`chatgpt_account_id`, `chatgpt_user_id`, `plan_type`, `email`, `workspace_id`, `workspace_label`, `seat_type`, `last_refresh`) that STRUCTURALLY cannot write token ciphertext (it has no parameter for it). Consequently a metadata-only writer holding a stale `Account` snapshot — loaded before a peer replica's guarded refresh — can never clobber a concurrent rotation, because the only code path that touches `refresh_token_encrypted` is the mandatory compare-and-set in `rotate_tokens`. Every caller MUST route to the correct method: token-rotation callers (the refresh persist and permanent-failure paths) to the guarded `rotate_tokens`, and metadata-only callers (the `chatgpt_account_id` backfill and the usage identity/plan/workspace sync) to `update_account_metadata`.

The `chatgpt_account_id` backfill (`_ensure_chatgpt_account_id`), which runs on every `ensure_fresh` — including the fast no-refresh path — for a legacy account still missing its `chatgpt_account_id`, MUST persist the derived `chatgpt_account_id` through the metadata-only writer, which structurally cannot touch token material. Its caller-time in-memory selection snapshot is not re-read under a claim, so routing the backfill through a token-writing method would risk clobbering a concurrent peer rotation of the single-use token that lands in the read→write window with already-consumed material; the metadata-only path removes that risk entirely (a concurrent rotation is simply not observable to this write, and the derived id is persisted without ever reading or writing the refresh-token ciphertext). No `ensure_fresh` path may perform an unconditional token write, and no metadata-only path may write token ciphertext at all.

The post-exchange token persist MUST NOT drop a freshly rotated token on a compare-and-set miss. After the upstream OAuth exchange has succeeded (the old single-use refresh token consumed, a new one minted), a compare-and-set miss — whether the bounded same-plaintext re-encryption retries are exhausted OR the claim/caller deadline cuts the retry loop — MUST NOT raise a transient `token_persist_conflict` in place of attempting to persist the new token. On any such miss the newly-rotated token MUST get a DEDICATED, small, bounded final-persist retry loop (a few guarded compare-and-set attempts with tiny backoff) keyed on the LAST-OBSERVED ciphertext, DELIBERATELY SEPARATE from the claim/caller deadline (persisting a valid single-use rotated token is worth a few extra milliseconds over budget); because each attempt is itself a compare-and-set it lands only when nothing changed since the read (no clobber) and misses harmlessly otherwise. On each miss the system MUST re-read once more and decide on the decrypted plaintext: a genuinely different stored plaintext means a peer rotation legitimately superseded ours and MUST be ADOPTED (never overwritten); the same plaintext merely re-encrypted MUST be RETRIED against the newly observed ciphertext within the dedicated budget; undecryptable material stops the dedicated retries. Because any ciphertext change means a writer committed and no realistic writer re-encrypts the same consumed token in a tight loop, the dedicated retries land the rotation within a couple of attempts in every realistic case. Only if the dedicated final retries are ALL exhausted while the stored material stays the already-consumed token does the system reach a SAFE TERMINAL OUTCOME: it MUST NOT drop the rotation behind a bare transient `token_persist_conflict` that a later blind retry would turn into an `invalid_grant`/reauth PERMANENT knockout of a healthy account, and MUST instead FAIL CLOSED by flagging the account `REAUTH_REQUIRED` through the SAME ciphertext-guarded status compare-and-set (adopting a genuine peer rotation observed in the guard window, never clobbering it; demoting the transient conflict to a last resort only if even the guarded status write cannot land). The deadline therefore bounds the RETRY LOOP and the network/admission waits, never the dedicated final-persist retries or the safe terminal flag — a crashed-storm retry budget can never be the reason a freshly minted token is dropped while the database keeps a consumed one, nor the reason a healthy account is permanently knocked out.

The permanent-status downgrade MUST have a SINGLE guarded authority. `AuthManager` (`_handle_permanent_refresh_failure`) owns the primary refresh-token-ciphertext-guarded compare-and-set. The proxy load balancer's `mark_permanent_failure` MUST NOT perform an UNGUARDED database status write on the permanent-refresh-failure path: its persistence MUST route through a compare-and-set conditioned on the account's refresh-token ciphertext (`update_status_if_current` with `expected_refresh_token_encrypted`), so a concurrent peer re-authentication/import rotation causes a MISS instead of clobbering the peer's repaired `ACTIVE`/rotated row back to `reauth_required` (and tearing down its sticky/bridge sessions). A genuine permanent failure MUST still result in exactly ONE guarded database downgrade: in the single-caller case `AuthManager` has already CAS-written the downgrade and mutated the in-memory object, so the load balancer's guarded write is predicate-skipped as redundant; the load balancer's guarded write covers only the callers whose in-memory object did not go through that CAS (an intra-process singleflight joiner sharing the winner's permanent error) and non-refresh permanent failures. No path may perform an unguarded status downgrade write on the refresh-permanent-failure path. The local routing overlay MUST honor the guarded-CAS result: `mark_permanent_failure` MUST mark the account routing-unavailable in this replica's local overlay ONLY when the guarded downgrade actually applied (the compare-and-set landed, or no write was needed because the primary authority already CAS-wrote it). When the compare-and-set MISSES because a peer replica repaired/rotated the row (the database row is left `ACTIVE`), the caller MUST NOT mark the account routing-unavailable — excluding a freshly repaired healthy account from local routing would be a self-inflicted routing loss that undermines the CAS guard — so the account remains selectable in this replica.

The proxy warmup submit path MUST classify a refresh failure with the same taxonomy as the core proxy request paths: a transient cross-replica refresh-CLAIM-CONTENTION failure (`is_transient_refresh_contention` — the `refresh_claim_timeout`, `status_downgrade_conflict`, and `token_persist_conflict` codes) MUST surface as a retryable `upstream_unavailable` in the warmup result and request log, NOT as `invalid_api_key`, because the account's OAuth credentials are healthy (only its refresh claim is held by a peer replica). A permanent `RefreshError` keeps its `invalid_api_key` classification (and marks the permanent failure), and a genuine non-contention transport-level `RefreshError` also keeps `invalid_api_key`.

#### Scenario: Legacy chatgpt_account_id backfill routes through the metadata-only writer

- **GIVEN** a legacy account whose `chatgpt_account_id` is unset but whose stored id-token yields a derivable `chatgpt_account_id`
- **AND** the account's token material is fresh, so `ensure_fresh` takes the no-refresh fast path straight into the backfill
- **WHEN** `ensure_fresh` runs and persists the derived `chatgpt_account_id`
- **THEN** the write goes through the metadata-only repository method, which has no parameter for token ciphertext and therefore never reads or writes `refresh_token_encrypted`
- **AND** a concurrent peer rotation of the single-use refresh token is untouched, because the backfill is structurally incapable of writing token material

#### Scenario: Repository refuses an unguarded refresh-token write

- **GIVEN** the accounts repository's token-writing method (`rotate_tokens`)
- **WHEN** any caller attempts to persist token ciphertext
- **THEN** the method requires a non-optional `expected_refresh_token_encrypted` compare-and-set predicate, so there is no code path that writes `refresh_token_encrypted` unconditionally
- **AND** a concurrent rotation committed after the caller read the expected ciphertext turns a stale writer into a guarded MISS (no write, no clobber), never an unconditional overwrite

#### Scenario: Metadata write cannot touch token material

- **GIVEN** the accounts repository's metadata-only method (`update_account_metadata`)
- **WHEN** an identity/plan/workspace sync writes account metadata from a stale in-memory snapshot
- **THEN** the method has no parameter for access/refresh/id token ciphertext and persists only metadata columns
- **AND** the stored token material is left exactly as it was, so a concurrent refresh-token rotation is never clobbered by a metadata write

#### Scenario: Proxy permanent-failure mark does not clobber a peer's rotated repair

- **GIVEN** a proxy caller holds a stale in-memory account object (still `ACTIVE`, holding the OLD refresh-token ciphertext that just failed permanently) — for example an intra-process singleflight joiner that received the winner's re-raised permanent `RefreshError`
- **AND** a peer replica has already re-authenticated/rotated that account in the database to `ACTIVE` with a freshly rotated refresh token
- **WHEN** the proxy calls `mark_permanent_failure` for the account
- **THEN** the guarded status compare-and-set (conditioned on the old refresh-token ciphertext) MISSES the rotated ciphertext and performs no write
- **AND** the peer's repaired `ACTIVE`/rotated row is NOT clobbered back to `reauth_required` and its sessions are not torn down
- **AND** the caller MUST NOT mark the account routing-unavailable in this replica's local overlay, so the freshly repaired `ACTIVE` account remains selectable here

#### Scenario: Proxy permanent-failure mark still downgrades when no peer rotation occurred

- **GIVEN** a genuine permanent refresh failure with no concurrent peer rotation (the in-memory refresh-token ciphertext matches the stored row)
- **WHEN** the proxy calls `mark_permanent_failure` for the account
- **THEN** the single guarded status compare-and-set lands and the account is downgraded to `reauth_required`
- **AND** the account IS marked routing-unavailable in this replica's local overlay (excluded from local selection), because the permanent downgrade actually applied

#### Scenario: Post-exchange persist runs dedicated final retries when the deadline cuts the retry loop

- **GIVEN** a claim winner completed the upstream exchange (new refresh token minted, old one consumed) and enters the token-persist compare-and-set loop while holding the claim
- **AND** the guarded compare-and-set keeps missing on a sustained same-plaintext re-encryption storm while the claim/caller deadline has already passed
- **WHEN** the deadline cuts the retry loop
- **THEN** the loop stops retrying but STILL runs the DEDICATED, bounded final-persist retries keyed on the last-observed ciphertext (which are separate from the deadline), NOT the full attempt budget, and NEVER an unconditional write
- **AND** only if those dedicated final retries are ALL exhausted while the stored material stays the already-consumed token does the persist reach the SAFE TERMINAL OUTCOME, flagging the account `REAUTH_REQUIRED` through the guarded status compare-and-set rather than dropping the rotation behind a bare transient `token_persist_conflict` that a later blind retry would turn into a permanent knockout
- **AND** the claim is released so the total claim-hold stays within the caller budget plus the small fixed dedicated-retry headroom and release

#### Scenario: Deadline-cut persist lands the rotated token when the stored plaintext is unchanged

- **GIVEN** a claim winner completed the upstream exchange and the claim/caller deadline has already elapsed
- **AND** the stored refresh-token plaintext is still exactly the consumed token (only re-encrypted), so the first guarded write missed on the shifted ciphertext
- **WHEN** the deadline cuts the retry loop and the final ciphertext-guarded persist runs against the last-observed ciphertext
- **THEN** the final guarded write lands the freshly rotated token, the database no longer holds the consumed token, and NO transient conflict is raised

#### Scenario: Deadline-cut persist adopts a genuine peer rotation on the final re-read

- **GIVEN** a claim winner completed the upstream exchange and the claim/caller deadline has already elapsed
- **AND** a genuinely different peer rotation lands right before the final guarded persist
- **WHEN** the final ciphertext-guarded persist misses the peer's ciphertext and the persist re-reads the row
- **THEN** the stored plaintext is genuinely different, so the peer rotation is ADOPTED (the winner's freshly rotated token is legitimately superseded) rather than overwritten, and no unconditional write is ever issued

#### Scenario: Warmup refresh-claim contention surfaces upstream_unavailable, not invalid_api_key

- **GIVEN** two replicas warm the same account concurrently and a peer replica holds the account's refresh claim
- **WHEN** the warmup submit path's `_ensure_fresh_with_budget` raises a transient `refresh_claim_timeout` (`is_refresh_claim_contention`)
- **THEN** the warmup result and request log record a retryable `upstream_unavailable` error code
- **AND** the healthy account is NOT reported as an `invalid_api_key` authentication failure

#### Scenario: Pinned compact preflight transport-error / permanent failure settles the reservation before raising

- **GIVEN** a file/previous-response-pinned compact-responses request over the HTTP bridge / forwarded path with an `api_key_reservation_override` and `owns_reservation` false
- **AND** its freshness-check preflight fails with either a genuine OAuth `transport_error` `RefreshError` or a permanent `RefreshError`
- **WHEN** the preflight exception handler reaches its terminal raise
- **THEN** the compact API-key usage reservation is settled (released via `_settle_compact_api_key_usage`) before the error is raised, so it does not leak held API-key quota

### Requirement: Warm-up attempt dedup is atomic across processes

Limit warm-up attempt deduplication SHALL be enforced by the database as a
single atomic statement so that it holds across replicas and across processes
sharing one SQLite file: the tolerance-window duplicate check and the attempt
insert MUST NOT be separable into a check-then-act sequence observable by
concurrent writers, and on PostgreSQL concurrent attempt inserts for the same
account and window MUST be serialized. Two warm-up attempts whose `reset_at`
values differ by no more than the configured tolerance MUST NOT both persist
for the same account and window. Per-process locks MAY additionally throttle
local writes but MUST NOT be the mechanism that guarantees dedup.

#### Scenario: Two processes observe near-duplicate reset candidates

- **GIVEN** two refresh workers in separate processes share one database
- **AND** both observe the same account and window with `reset_at` values that
  differ by less than the configured tolerance
- **WHEN** both record a warm-up attempt concurrently
- **THEN** at most one attempt row persists for that account/window tolerance
  window
- **AND** the losing worker receives no attempt and sends no warm-up probe

#### Scenario: Exact-tuple duplicates remain constrained

- **GIVEN** a warm-up attempt already persists for an account, window, and
  `reset_at` tuple
- **WHEN** another worker inserts the identical tuple despite the atomic guard
- **THEN** the unique constraint rejects the duplicate
- **AND** the worker treats the rejection as a dedup skip rather than an error

### Requirement: Compact failover settles before account-health writes

When `compact_responses` holds an API-key usage reservation, it MUST NOT write account health for a compact upstream failure until that reservation has been settled or released. A `failover_next` decision MUST keep the same reservation for the next account and MUST defer the failed account's health write until the next settlement. Timeout and exhaustion terminals MUST keep settle-then-health order. Compact MUST NOT acquire a second reservation mid-request. If usage finalization fails but the fail-safe reservation release succeeds, compact MUST flush deferred health before surfacing `usage_settlement_failed`. If the reservation remains held because that fail-safe release also fails, deferred health MUST stay unapplied. After a compact reservation is finalized, a deferred health-persistence failure MUST NOT replace the successful compact response. If compact exits through cancellation or any exception other than a `ProxyResponseError` that already settled, it MUST settle or release the reservation and flush deferred health before propagating that exception. A later account-selection budget timeout after `failover_next` MUST use that same settle-and-flush path. Deferred health flush MUST complete even if the compact request is cancelled while that flush is awaiting a health write. If one deferred health write fails, compact MUST still attempt the remaining deferred health writes.

#### Scenario: Compact failover_next defers health until settle

- **GIVEN** a compact request with a held API-key reservation
- **AND** the first account fails with a `failover_next` class
- **WHEN** a later account completes and settlement runs
- **THEN** `_handle_stream_error` for the failed account runs only after that settlement
- **AND** the request does not acquire another reservation

#### Scenario: Compact timeout still settles before health

- **GIVEN** a compact request whose upstream call times out
- **WHEN** the timeout branch records account health
- **THEN** the reservation is settled before `_handle_stream_error`

#### Scenario: Compact HTTP 500 failover defers health until settle

- **GIVEN** a compact request with a held API-key reservation
- **AND** the first account exhausts same-account HTTP 500 retries
- **WHEN** a later account completes and settlement runs
- **THEN** `_handle_proxy_error` and extra `record_errors` for the failed account run only after that settlement

#### Scenario: Compact route failure after failover still applies deferred health

- **GIVEN** a compact request that deferred health on `failover_next`
- **WHEN** the next account raises `UpstreamProxyRouteError`
- **THEN** the reservation is settled
- **AND** the deferred health write still runs

#### Scenario: Compact refresh/connect failover defers health until settle

- **GIVEN** a compact request with a held API-key reservation
- **AND** the first account fails a retryable freshness/connect or post-401 forced-refresh transport error
- **WHEN** a later account completes and settlement runs
- **THEN** `_handle_stream_error` for the failed account runs only after that settlement

#### Scenario: Compact second 401 failover defers health until settle

- **GIVEN** a compact request with a held API-key reservation
- **AND** the same account returns 401 again after a forced refresh
- **WHEN** a later account completes and settlement runs
- **THEN** `_handle_proxy_error` for the failed account runs only after that settlement

#### Scenario: Compact permanent refresh settles before the health mark

- **GIVEN** a compact request with a held API-key reservation
- **AND** the post-401 forced refresh raises a permanent `RefreshError`
- **WHEN** the compact request records the permanent account failure
- **THEN** the reservation is settled before `mark_permanent_failure`

#### Scenario: Compact fallback release still flushes deferred health

- **GIVEN** a compact request that deferred health on `failover_next`
- **AND** a later account completes but usage finalization fails
- **AND** the fail-safe reservation release succeeds
- **WHEN** settlement surfaces `usage_settlement_failed`
- **THEN** the deferred health write still runs
- **AND** it runs before the `usage_settlement_failed` error is raised

#### Scenario: Compact unsettled reservation keeps deferred health unapplied

- **GIVEN** a compact request that deferred health on `failover_next`
- **AND** both usage finalization and fail-safe release fail
- **WHEN** settlement surfaces `usage_settlement_failed`
- **THEN** the deferred health write does not run

#### Scenario: Compact success survives deferred health persistence failure

- **GIVEN** a compact request that deferred health on `failover_next`
- **AND** a later account completes and usage finalization succeeds
- **WHEN** the deferred health write raises
- **THEN** the successful compact response is still returned

#### Scenario: Compact unexpected exit still flushes deferred health

- **GIVEN** a compact request that deferred health on `failover_next`
- **WHEN** the next account attempt raises cancellation or another non-proxy exception
- **THEN** the reservation is settled or released
- **AND** the deferred health write still runs
- **AND** the original exception is propagated

#### Scenario: Compact deferred health flush completes under cancellation

- **GIVEN** a compact request that deferred health on `failover_next`
- **AND** a later account completed and settlement started flushing
- **WHEN** the request is cancelled during the deferred health write
- **THEN** the deferred health write still completes

#### Scenario: Compact continues flushing after one deferred health write fails

- **GIVEN** a compact request that deferred health for more than one failed account
- **WHEN** the first deferred health write raises
- **THEN** later deferred health writes are still attempted

#### Scenario: Compact selection timeout after failover still flushes deferred health

- **GIVEN** a compact request that deferred health on `failover_next`
- **WHEN** selecting the next account exhausts the request budget
- **THEN** the reservation is settled or released
- **AND** the deferred health write still runs
- **AND** the original budget-timeout error is propagated

### Requirement: Compact budget-exhausted terminals settle the API-key reservation before raising

On the HTTP bridge / forwarded compact path the caller passes an `api_key_reservation_override` with `owns_reservation` false, making `compact_responses` the SOLE settler of the API-key usage reservation; therefore EVERY budget-exhausted terminal raise in the compact request path that is reached with a held, unsettled reservation MUST settle the compact API-key usage reservation (release it via `_settle_compact_api_key_usage` with `response` `None`) BEFORE raising the budget-exhausted `ProxyResponseError` (`upstream_request_timeout`), so held API-key quota is not leaked. This MUST apply to the outer-loop preflight budget terminals (before the freshness check, before the freshness reserve, and after the freshness check) and to the post-401 forced-refresh preflight budget terminal, each of which propagates straight to the outer `except ProxyResponseError` handler (which does not settle) and the `finally` (which only writes a request log). The terminal MUST preserve its prior escalation: it still raises the same `502` `upstream_request_timeout` error after settling, and it MUST still release the selected account's `response_create` lease where it already did so. A budget-exhausted terminal that is caught by an enclosing handler that already settles the reservation before raising — the inner upstream-call budget terminals, whose `upstream_request_timeout` error is settled by the retry loop's `upstream_request_timeout` / account-neutral branch — MUST NOT settle a second time, so the reservation is never double-settled.

#### Scenario: Compact preflight budget exhaustion settles the reservation before raising

- **GIVEN** a compact-responses request invoked through the HTTP bridge / forwarded path with an `api_key_reservation_override` and `owns_reservation` false
- **WHEN** a budget-exhausted terminal fires on the compact preflight (the request budget is already exhausted at a freshness-check preflight or post-401 forced-refresh preflight budget check)
- **THEN** the compact API-key usage reservation is settled (released via `_settle_compact_api_key_usage`) before the budget-exhausted error is raised, so it does not leak held API-key quota
- **AND** the client receives the `502` `upstream_request_timeout` error unchanged

#### Scenario: Inner upstream-call budget terminal is not double-settled

- **GIVEN** a compact-responses request whose inner `_call_compact` budget check finds the request budget exhausted and raises the budget-exhausted `upstream_request_timeout` error
- **WHEN** the enclosing retry-loop `except ProxyResponseError` handler settles the reservation on the `upstream_request_timeout` branch before raising
- **THEN** no additional settle is performed at the inner terminal, so the reservation is settled exactly once

### Requirement: Force Probe settles replica-local probing health

After the operator Force Probe request and its immediate usage refresh complete, the system MUST report the result to the process-local load balancer. Before settling an HTTP 2xx response, the load balancer MUST reload the refreshed standard usage rows and apply the same elapsed-window, weekly-only-primary, zero-primary-capacity, plan-applicable monthly-window, and long-window normalization used by ordinary account selection. The loaded account and usage snapshot MUST remain usable after its repository session rolls back and closes, without lazy database reads during settlement. The settlement MUST apply only when the replica-local health-observation version has not changed since snapshot loading began, so a newer failure or other health observation cannot be cleared by an older probe result. An accepted 2xx settlement MUST count as one successful probe observation, clear replica-local transient error state, and advance the existing fixed probe-success state machine only when the normalized status and usage remain eligible to probe. Reaching the fixed success-streak requirement MUST return the account to `HEALTHY` routing.

A non-2xx upstream response or the network-failure sentinel MUST NOT count as a successful observation and MUST reset an in-progress probe-success streak. Probe settlement MUST NOT override a persisted hard-blocked status or usage condition, invent a persistent account error, or change the Force Probe response schema.

#### Scenario: Successful Force Probes rehabilitate a probing account

- **GIVEN** an active account is in the process-local probing tier with usage below the fixed drain thresholds
- **WHEN** Force Probe receives HTTP 2xx enough consecutive times to meet the fixed success-streak requirement
- **THEN** each response contributes one successful probe observation
- **AND** the account returns to the healthy tier on that replica

#### Scenario: Rejected Force Probe cannot restore health

- **GIVEN** an account is in the process-local probing tier with an in-progress success streak
- **WHEN** Force Probe receives HTTP 400 or another non-2xx response
- **THEN** the response does not count as a success
- **AND** the in-progress success streak is reset
- **AND** the account does not become healthy from that result

#### Scenario: Usage pressure still prevents recovery

- **GIVEN** Force Probe receives HTTP 2xx for an account whose refreshed usage remains at or above a fixed drain threshold
- **WHEN** the result is settled into process-local health
- **THEN** the account remains draining rather than becoming probing or healthy

#### Scenario: Monthly usage participates in Force Probe settlement

- **GIVEN** a plan whose applicable long window is monthly and whose refreshed monthly usage is at the fixed long-window drain threshold
- **WHEN** Force Probe receives HTTP 2xx and settles local health
- **THEN** the monthly row is normalized as the effective long window
- **AND** the account remains draining

#### Scenario: Weekly-only primary is not treated as a short window

- **GIVEN** an account whose refreshed weekly-only usage is stored in the primary slot above the short-window drain threshold but below the long-window drain threshold
- **WHEN** Force Probe receives HTTP 2xx and settles local health
- **THEN** that row is normalized into the long window
- **AND** it does not drain the account as short-window usage

#### Scenario: Zero-capacity primary row does not drain a free account

- **GIVEN** an active free-plan account has a stored primary row above the short-window drain threshold
- **AND** the plan has zero primary-window capacity while applicable monthly usage remains healthy
- **WHEN** Force Probe receives HTTP 2xx and settles local health
- **THEN** the primary row is excluded from health-tier evaluation
- **AND** the successful probe can advance recovery instead of returning the account to draining

#### Scenario: Newer failure wins over in-flight Force Probe success

- **GIVEN** Force Probe has begun loading an account and its refreshed usage for a successful result
- **AND** the replica records a newer upstream failure before probe settlement
- **WHEN** the older successful probe attempts to settle
- **THEN** settlement is rejected as stale
- **AND** the newer transient error state and reset success streak remain intact

#### Scenario: Repository teardown does not discard accepted probe settlement

- **GIVEN** an accepted Force Probe has completed its usage refresh
- **AND** its settlement read session rolls back and closes before the account lock is reacquired
- **WHEN** refreshed usage is absent, partially populated, or includes both short and applicable long windows
- **THEN** settlement uses loaded account and usage snapshots without accessing expired ORM attributes
- **AND** eligible probing accounts advance the existing success streak
- **AND** blocked or draining accounts retain the existing status and usage protections

#### Scenario: Lease-only activity preserves accepted probe settlement

- **GIVEN** an accepted Force Probe has loaded its account and usage snapshot
- **AND** another request acquires and releases a lease without recording new health evidence
- **WHEN** Force Probe settles after its repository session closes
- **THEN** the lease-only version changes do not discard the successful probe observation

### Requirement: Implausible persisted rate-limit deadlines do not block recovery

Background usage refresh MUST treat a persisted `rate_limited` reset deadline
as invalid when it is non-finite, elapsed, or beyond
`RATE_LIMIT_RESET_MAX_HORIZON_SECONDS` (366 days) plus the less-than-one-second
whole-second persistence tolerance. An invalid deadline MUST NOT be treated as
an unexpired explicit cooldown. When the account carries `blocked_at`, recovery
MUST still honor the existing 30-second minimum floor and MUST still require
the existing fresh available quota evidence recorded after the block. Without
`blocked_at`, recent available evidence SHALL suffice. Every applicable quota
window MUST report below `100%` usage before recovery.

#### Scenario: Scheduler recovers an implausible persisted cooldown

- **WHEN** an account is persisted as `rate_limited` with a reset deadline more than 366 days in the future
- **AND** its persisted `blocked_at` minimum floor has elapsed
- **AND** a later background usage refresh writes fresh available quota evidence
- **THEN** the scheduler treats the reset deadline as invalid
- **AND** marks the account `active`
- **AND** clears persisted `reset_at` and `blocked_at`

#### Scenario: Scheduler preserves a plausible unexpired cooldown

- **GIVEN** an account is persisted as `rate_limited` with a finite reset deadline within 366 days
- **AND** that deadline has not elapsed
- **WHEN** a later background usage refresh writes fresh available quota evidence
- **THEN** the scheduler leaves the account `rate_limited`

#### Scenario: Scheduler recovers an implausible legacy deadline without a block marker

- **GIVEN** an account is persisted as `rate_limited` with an implausible reset deadline and no `blocked_at`
- **WHEN** a later background usage refresh writes recent available quota evidence for every applicable window
- **THEN** the scheduler marks the account `active`
- **AND** clears persisted `reset_at`

### Requirement: Weekly-primary remap tiebreak is data-aware within a fetch

The weekly-primary to secondary remap tiebreak (`should_use_weekly_primary` / `normalize_weekly_only_rows`) MUST be data-aware within a single refresh fetch and MUST NOT let a sub-second `recorded_at` difference between same-fetch rows decide the winner.

A row carries real quota metadata when it has a positive `window_minutes` AND a non-null `reset_at`; a row that lacks both is a no-data placeholder. For the data-aware tiebreak, a no-data placeholder MUST be classified as the absence of a measurement and MUST NOT be treated as a measurement of zero usage merely because its stored `used_percent` is zero — a timestamped placeholder must not beat an untimestamped real row, and a same-fetch real row must not be displaced by a placeholder. When two competing rows are from the same fetch (their `recorded_at` values differ by at most `SIBLING_FETCH_MARGIN_SECONDS`, 5.0 seconds, or one/both timestamps are unavailable), a weekly `primary` row that carries real quota metadata MUST be selected over a competing `secondary` row that is a no-data placeholder, and a real `secondary` row MUST be selected over a no-data `primary` placeholder. (Rendering a newer no-data placeholder that wins a cross-fetch comparison as an explicit "unavailable" window is out of scope for this change; the cross-fetch winner is rendered per existing placeholder rules.)

When both rows carry `recorded_at` and their difference is strictly greater than `SIBLING_FETCH_MARGIN_SECONDS`, the rows are from genuinely different fetches and the newer row MUST win — a later fetch is more authoritative about what upstream currently reports. This preserves the pre-fix cross-fetch behavior so a stale real weekly primary cannot freeze the weekly value over a fresh placeholder from a later fetch.

This tiebreak MUST be shared by every consumer of `should_use_weekly_primary`, including account-summary remap, dashboard overview and projection aggregation, and per-bucket account usage trend remap, so the weekly quota is reported consistently across all surfaces.

#### Scenario: Same-fetch real weekly primary beats a no-data secondary placeholder

- **GIVEN** an account whose latest `primary` usage row reports a weekly window (`window_minutes == 10080`) with a non-null `reset_at` and `used_percent` below 100
- **AND** the latest `secondary` usage row is a no-data placeholder (`window_minutes` falsy or null, `reset_at` null, `used_percent` 0.0, no credit metadata)
- **AND** the two rows were recorded within `SIBLING_FETCH_MARGIN_SECONDS` (5.0 seconds) of each other in the same refresh cycle
- **WHEN** the system derives the effective secondary (weekly) usage window for account summaries, dashboard overview/projection aggregation, or account usage trends
- **THEN** the weekly `primary` row is selected as the source of weekly usage
- **AND** the reported weekly remaining percent equals `100 - primary.used_percent`
- **AND** the reported value does not jump to 100% remaining

#### Scenario: Real secondary beats a no-data primary placeholder in the same fetch

- **GIVEN** an account whose latest `secondary` usage row carries real quota metadata (positive `window_minutes` and a non-null `reset_at`)
- **AND** the latest `primary` usage row is a no-data placeholder
- **AND** the two rows were recorded within `SIBLING_FETCH_MARGIN_SECONDS` of each other
- **WHEN** the system derives the effective secondary usage window
- **THEN** the real `secondary` row is selected as the source of weekly usage
- **AND** the reported weekly remaining percent reflects that row's `used_percent`

#### Scenario: Genuinely newer row from a later fetch wins regardless of metadata

- **GIVEN** an account whose latest `primary` usage row reports a weekly window with real quota metadata but was written in an earlier fetch
- **AND** a later fetch wrote a competing `secondary` row whose `recorded_at` is more than `SIBLING_FETCH_MARGIN_SECONDS` (5.0 seconds) after the primary row
- **WHEN** the system derives the effective secondary usage window
- **THEN** the newer row from the later fetch is selected
- **AND** the stale real weekly primary does not freeze the weekly value indefinitely

#### Scenario: Two real same-fetch weekly rows resolve by reset-at precedence

- **GIVEN** an account whose latest `primary` and `secondary` usage rows both carry real quota metadata
- **AND** the two rows were recorded within `SIBLING_FETCH_MARGIN_SECONDS` (5.0 seconds) of each other in the same refresh cycle
- **WHEN** the system derives the effective secondary usage window across repeated refresh cycles
- **THEN** the selected row is determined by reset-at precedence and the stable weekly-primary default
- **AND** the selection does not flip between the two rows on a sub-second `recorded_at` difference

### Requirement: Standard usage refresh snapshots persist atomically

For one account's successful upstream usage response, the system MUST persist every available normalized standard usage window (`primary`, `secondary`, and any applicable `monthly` window) in one database transaction. All standard rows from that response MUST use the same capture timestamp. If any standard row cannot be persisted or the transaction cannot commit, the system MUST roll back the transaction so none of that response's standard rows becomes visible, and a caller-owned database session MUST remain open and reusable. This atomic unit applies to standard `usage_history` rows; additional per-model usage history and independent live-ingest writes retain their existing persistence contracts.

#### Scenario: Multi-window response commits as one snapshot

- **WHEN** a successful account usage response contains multiple normalized standard windows
- **THEN** the system persists all of those standard rows in one transaction with one shared capture timestamp

#### Scenario: Later row failure leaves no partial snapshot

- **WHEN** persistence fails after at least one standard row from an account response has been staged
- **THEN** the system rolls back the transaction and no standard row from that response is visible

#### Scenario: Caller retains its session after rollback

- **WHEN** a caller-owned session is used for a standard usage snapshot and the snapshot transaction fails
- **THEN** the repository leaves that session open and reusable after rolling back the failed transaction

### Requirement: Owner-forwarded compact settlement failures fail closed

An HTTP-bridge owner MUST treat any persistence exception while finalizing or
releasing a forwarded compact API-key usage reservation as a failed settlement,
and MUST NOT swallow it.
The owner MUST log the persistence failure, MUST attempt to release the
reservation through a fresh repository context, and MUST surface a `502`
`usage_settlement_failed` server error regardless of whether that fail-safe
release succeeds. The settlement failure MUST carry trusted internal provenance
that is checked before compact upstream retry, failover, and account-health error
handling, so the compact request is not sent upstream again and the selected
account is not penalized for a local persistence failure. When the reservation
is still `reserved` when the fail-safe release begins and that release succeeds,
the reservation's final status MUST be `released`. This behavior MUST NOT add or
alter stale-reservation cleanup or WebSocket health handling.

#### Scenario: Forwarded compact finalization fails after upstream success

- **GIVEN** a signed owner-forwarded compact request whose API-key reservation is `reserved`
- **AND** the upstream compact succeeds but usage finalization raises a persistence exception
- **WHEN** the owner handles the settlement failure
- **THEN** the owner attempts a fail-safe reservation release through a fresh repository context
- **AND** the request returns `502` with error code `usage_settlement_failed`
- **AND** the upstream compact is called exactly once and no account-health error is recorded
- **AND** when the reservation is still `reserved` at fail-safe release and that release succeeds, its status is `released`

### Requirement: Reset-confirmed warm-up follows the plan-applicable long window

When reset-confirmed limit warm-up evaluates an account's selected long quota
window, the system MUST use the monthly usage row when that account's plan has
monthly quota capacity and MUST otherwise use the secondary usage row. The
persisted warm-up attempt MUST retain the canonical window name from the
selected usage row.

#### Scenario: Free monthly reset triggers one monthly warm-up

- **GIVEN** limit warm-up is enabled globally and for a free-plan account
- **AND** long-window warm-up is selected
- **AND** the account's previous monthly usage sample was exhausted
- **WHEN** background usage refresh records a newer monthly sample with
  available quota and a later `reset_at`
- **THEN** the system sends at most one warm-up request for that
  account/monthly/reset tuple
- **AND** the durable warm-up attempt records `window="monthly"`

#### Scenario: Paid plans retain secondary long-window warm-up

- **GIVEN** an account plan has no monthly quota capacity
- **AND** primary and secondary usage samples are available
- **WHEN** background usage refresh evaluates long-window warm-up
- **THEN** the system uses the secondary usage row
- **AND** it does not substitute an unrelated monthly row

#### Scenario: First monthly sample is not treated as a reset

- **GIVEN** a free-plan account has no previous monthly usage sample
- **AND** its latest secondary sample is exhausted
- **WHEN** background usage refresh records the account's first monthly sample
- **THEN** the system does not compare the secondary and monthly `reset_at`
  values as one window
- **AND** it does not send a reset-confirmed warm-up for that transition

#### Scenario: Scheduler scopes monthly snapshots to the selected account

- **GIVEN** multiple accounts are eligible for background usage refresh
- **AND** one account is selected for the current scheduler slice
- **WHEN** the scheduler loads before and after usage for warm-up evaluation
- **THEN** monthly lookups are filtered to the selected account
- **AND** monthly usage from another account cannot create a warm-up attempt

### Requirement: Auth Guardian candidate handoff survives session closure

Auth Guardian MUST preserve stable account identities while its candidate-query session is active and MUST execute selected refresh work after that session closes without reading unloaded or expired state from detached persistence objects. Each selected account MUST still be re-read in the separately owned refresh session before eligibility is confirmed and credentials are refreshed.

#### Scenario: Stale candidate crosses the query-session boundary

- **GIVEN** a stale eligible account is selected during an Auth Guardian pass
- **WHEN** the candidate-query session closes before per-account refresh work begins
- **THEN** Auth Guardian refreshes the selected account without a detached-instance failure
- **AND** the refresh worker re-reads the account in its own session before refreshing it

### Requirement: Confirmed usage reset recovery

After an accepted reset-credit redemption, each managed-account path SHALL refresh usage. Only a confirmed reset with a positive reset count permits one account-pinned wake request followed by a second usage refresh when usage still shows exhaustion. The request SHALL retain the resolved per-account proxy binding and SHALL fail closed when that route is unavailable. A fresh sample already proving a reset SHALL avoid the wake request. The original successful redemption SHALL remain successful if recovery fails.

For reset-credit early recovery, the system SHALL clear a previous quota block and its cooldown only when corresponding quota samples prove that usage dropped below exhaustion and reset_at advanced by at least 60 seconds, and every applicable reported window has available quota. Ordinary post-deadline recovery without an earlier primary sample MAY still clear a rate-limited account when fresh long-window usage is available after the deadline. The write SHALL compare the previous status, reset deadline, and block marker so a newer block or hard-disabled state wins. Early release of a rate-limited or quota-exceeded account requires exactly one matching absolute deadline in the last pre-consume snapshot, an unambiguous matching duration in the fresh snapshot, and a block that predates the consume second. The recovery snapshot must still be newest when committed. Weekly-only accounts SHALL be recoverable from their secondary window. Usage still full or a timestamp unchanged SHALL NOT prove a reset.

#### Scenario: Reset credit wakes a stale weekly limiter

- **GIVEN** a rate-limited account with exhausted weekly quota
- **WHEN** upstream confirms redemption with a positive `windows_reset` count but the first usage fetch remains stale
- **THEN** one routed wake request and a second fetch are attempted
- **AND** confirmed reopened quota clears the old block and runtime cooldown
- **AND** the account summary and standard quota selection agree

#### Scenario: Recovery cannot erase a newer failure

- **GIVEN** a usage reset refresh is in progress
- **WHEN** a newer rate limit or a pause, reauthentication requirement, or deactivation is recorded
- **THEN** the older reset result does not clear that state

### Requirement: Bounded stale rollover wake

When account and global warm-up are enabled and usage synchronization observes an exhausted quota window whose absolute reset_at has elapsed, the system SHALL claim one wake attempt per account, window duration and reset boundary before dispatch, regardless of which slot reported it. Claims SHALL survive refresh ticks and concurrent workers. The wake SHALL use the same account proxy contract as explicit reset recovery. Transport failures and unchanged samples SHALL NOT trigger an unbounded retry loop. Hard-disabled accounts SHALL NOT be probed.

#### Scenario: Repeated stale weekly samples

- **GIVEN** upstream repeatedly returns the same exhausted, elapsed weekly window
- **WHEN** multiple usage synchronization passes or workers observe it
- **THEN** at most one claimed wake request is sent for that duration and boundary, even if the upstream slot changes
- **AND** an existing slot-keyed claim without a known duration prevents another wake at that boundary
- **AND** a later window boundary can have a new attempt
### Requirement: Streaming usage-limit failures request an immediate coalesced usage refresh

When an upstream stream fails with the error code `usage_limit_reached`, the proxy
MUST request an immediate usage refresh for the failing account in addition to
marking it rate limited. The refresh MUST run as a tracked background task that
never blocks or alters the response, MUST load the account from a fresh
background-session row rather than the request's `Account` instance, and MUST
bypass the usage freshness gate. Usage refreshes run on two per-account
singleflight lanes: the background scheduler and forced refreshes use the bare
account key with caller-bound sessions, while the rate-limit payload, fleet and
request-triggered refreshes use the owned-session key. A requested refresh MUST
join a refresh already in flight on either lane rather than starting a third
concurrent upstream fetch, and concurrent requests for the same account MUST
share a single in-flight owned-session refresh without queueing a successor
fetch. Repeated requests for the same account within a fixed 15 second window
MUST be dropped. The request MUST be
skipped when usage refresh is disabled, when the account is in usage-refresh auth
cooldown, or when the fresh row is missing, `paused`, `reauth_required`, or
`deactivated`. When the requested (or joined) refresh writes usage rows it MUST
invalidate the account selection cache, so the next selection observes the new
usage evidence without waiting out the cache TTL. Plain `rate_limit_exceeded`
throttling and quota error codes MUST NOT request a refresh.

#### Scenario: A 429 storm produces a single upstream fetch

- **GIVEN** twenty concurrent streams on one account fail upstream with `usage_limit_reached`
- **WHEN** each failure requests a usage refresh
- **THEN** at most one upstream usage fetch runs for that account
- **AND** every failure's response is unaffected by the refresh

#### Scenario: A request joins the scheduler's in-flight refresh

- **GIVEN** the background scheduler is refreshing an account on the bare account singleflight key
- **WHEN** a stream on that account fails with `usage_limit_reached`
- **THEN** the requested refresh waits on the scheduler's in-flight refresh and records its outcome
- **AND** no additional upstream fetch starts

#### Scenario: A request joins an in-flight owned-session refresh

- **GIVEN** the rate-limit payload path or another request is refreshing an account on the owned-session singleflight key
- **WHEN** a stream on that account fails with `usage_limit_reached`
- **THEN** the requested refresh joins that in-flight refresh
- **AND** no additional upstream fetch starts

#### Scenario: Repeats inside the debounce window are dropped

- **GIVEN** a usage refresh was requested for an account less than 15 seconds ago
- **WHEN** another stream on that account fails with `usage_limit_reached`
- **THEN** no new refresh is requested
- **AND** a failure after the window elapses requests a refresh again

#### Scenario: The pool reports usage exhaustion on the next selection

- **GIVEN** the last selectable account's stream fails upstream with `usage_limit_reached`
- **AND** a selection between the rate-limit mark and the refresh's row write repopulated the selection cache without usage evidence
- **AND** the requested refresh writes a usage row at or above 100 % with its reset time
- **WHEN** the next request selects an account
- **THEN** the written row has invalidated the selection cache
- **AND** selection fails with the structured `usage_limit_reached` failure carrying that `resets_at`
- **AND** it does not wait for the next scheduled refresh interval or the selection cache TTL

#### Scenario: The request never mutates the streaming request's account

- **GIVEN** a stream fails with `usage_limit_reached` for an `Account` bound to the request session
- **WHEN** the requested refresh runs
- **THEN** it reads and updates only the fresh background-session row
- **AND** the request's `Account` instance is neither read nor written by the refresh

#### Scenario: Ineligible rows and disabled refresh are skipped

- **GIVEN** usage refresh is disabled, or the account is in auth cooldown, or its fresh row is missing, `paused`, `reauth_required`, or `deactivated`
- **WHEN** a stream on that account fails with `usage_limit_reached`
- **THEN** no upstream usage fetch runs

### Requirement: Permanent refresh failure preserves request eligibility

Permanent refresh credential or session errors MUST mark the account `reauth_required`. This requirement refines existing refresh-failure requirements: any instruction to remove that status from request routing, tear down affinity, or add a process-local unavailable overlay MUST defer to the canonical status matrix in `account-routing`. Proactive and background refresh MUST continue to skip known-bad refresh material.

A separate upstream account-deactivation signal MUST continue to mark the account `deactivated` and apply existing hard-unavailable behavior.

#### Scenario: Refresh failure separates access and refresh eligibility

- **WHEN** refresh-token exchange fails permanently without an account-deactivation signal
- **THEN** the account becomes `reauth_required`
- **AND** proactive refresh stops
- **AND** ordinary requests may still use the stored access token

#### Scenario: Account deactivation remains hard-unavailable

- **WHEN** upstream reports that the account itself is deactivated
- **THEN** the account becomes `deactivated`
- **AND** it is removed from request routing and affinity

### Requirement: Claimless forced refresh reconciles fresh account state before exchange

When refresh coordination is unavailable or omitted, forced refresh MUST freshly re-read the account before exchange. A genuinely changed refresh-token fingerprint MUST cause the caller to adopt the peer row without exchange. Unchanged plaintext under new ciphertext MUST use the fresh ciphertext as the compare-and-set guard. Unchanged material in `reauth_required` or `deactivated` state MUST fail permanently without exchange.

#### Scenario: Same material uses the fresh guard

- **GIVEN** the fresh row contains the same refresh-token plaintext under different ciphertext
- **AND** the fresh status is non-terminal
- **WHEN** claimless forced refresh runs
- **THEN** successful rotation is persisted against the fresh ciphertext guard

#### Scenario: Genuine peer rotation is adopted

- **GIVEN** the fresh row contains a different refresh-token fingerprint
- **WHEN** claimless forced refresh runs
- **THEN** the peer row is adopted without upstream exchange or persistence

#### Scenario: Unchanged terminal material fails closed

- **GIVEN** the fresh row remains `reauth_required` with the same refresh-token fingerprint
- **WHEN** forced refresh runs
- **THEN** it fails permanently without exchanging the token

### Requirement: Refresh singleflight settlement cannot poison a successor

When a refresh task completes, it MUST mutate the inflight entry and
refresh-failure cache only if it is still the current inflight task for that
singleflight key. A completion from an older attempt MUST NOT publish or clear
negative-cache state belonging to a successor refresh.

#### Scenario: Failed attempt is followed by a live successor

- **GIVEN** a refresh task fails for a key
- **AND** a successor task for the same key is installed before the failed
  task's completion settlement runs
- **WHEN** another caller arrives while the successor is still in flight
- **THEN** the caller joins the successor task
- **AND** the failed attempt's error is not served from the negative cache

#### Scenario: Existing failure settlement has no successor

- **GIVEN** a refresh task fails and remains the current inflight task
- **WHEN** its completion settlement runs
- **THEN** the configured negative-cache cooldown behavior is preserved

### Requirement: Confirmed paid-to-Free transitions warm the new monthly window

When background usage refresh confirms that an opted-in active account changed
from a recognized paid plan to `free`, and that confirming refresh writes a
fresh monthly usage sample with a reset deadline and enough available quota for
the configured warm-up threshold, the system SHALL attempt one long-window
warm-up for that monthly quota window. Eligibility MUST NOT depend on the usage
percentage reported before the plan change.

The plan-transition exception SHALL apply only to an actual paid-to-Free change
confirmed by the refresh that wrote the monthly sample. It MUST NOT apply to a
single unconfirmed Free observation, an account that was already Free, or a
monthly sample left over from an earlier refresh. Ordinary same-window reset
detection MUST remain unchanged. The durable warm-up identity SHALL remain the
account, canonical `monthly` window, and monthly reset deadline. The confirming
monthly sample MUST report `used_percent < 100`; the configured minimum-
available threshold MAY impose a stricter lower usage limit.

#### Scenario: Confirmed paid-to-Free transition warms fresh monthly quota

- **GIVEN** an active opted-in account whose stored plan is a recognized paid plan
- **WHEN** background usage refresh confirms its transition to `free`
- **AND** that confirming refresh writes a monthly sample with a reset deadline and enough available quota
- **THEN** the system attempts one warm-up identified by the account, `monthly` window, and monthly reset deadline

#### Scenario: Previous usage percentage does not gate plan-transition warm-up

- **GIVEN** an active opted-in paid account whose previous selected quota sample was not exhausted
- **WHEN** background usage refresh confirms its transition to `free` and writes an eligible fresh monthly sample
- **THEN** the system attempts the monthly warm-up regardless of the previous usage percentage

#### Scenario: One unconfirmed Free observation does not warm

- **GIVEN** an active opted-in account whose stored plan is a recognized paid plan
- **WHEN** one background usage refresh reports `free` without satisfying downgrade confirmation
- **THEN** no plan-transition warm-up is attempted

#### Scenario: Already-Free account does not use the plan-transition exception

- **GIVEN** an active opted-in account whose stored plan was already `free`
- **WHEN** background usage refresh writes its first monthly sample without confirming a plan change
- **THEN** no plan-transition warm-up is attempted

#### Scenario: Stale monthly history does not warm after a plan change

- **GIVEN** an active opted-in account whose transition from a paid plan to `free` is confirmed
- **WHEN** the latest monthly sample predates the confirming refresh
- **THEN** no plan-transition warm-up is attempted

#### Scenario: Existing durable identity deduplicates the transition warm-up

- **GIVEN** a warm-up attempt already exists for an account, `monthly` window, and monthly reset deadline
- **WHEN** the same confirmed paid-to-Free transition is evaluated again
- **THEN** no second warm-up request is sent for that durable identity

### Requirement: Usage refresh confirms a workspace-less downgrade to Free before persisting it

Usage refresh MUST persist a stored account's transition from a recognized paid
plan to `free` for a workspace-less account once two consecutive workspace-less
usage refreshes of that account report `free`. Because each usage payload is
fetched with that account's own token, two consecutive agreeing observations
distinguish a real subscription expiry from the single degraded or
wrong-identity response the workspace-less plan guard defends against.

The first such observation MUST NOT mutate the stored plan and MUST NOT write
the usage sample; it MUST only record that a downgrade is pending for that
account. The pending downgrade MUST be discarded as soon as a subsequent
workspace-less refresh of that account reports a recognized paid plan, so a
transient `free` response never accumulates toward a downgrade. Confirmation
MUST be tracked per account and MUST NOT be shared between accounts.

Confirmation applies only to `free`. An unrecognized plan value MUST NOT be
confirmable, and a payload whose `workspace_id` conflicts with the account's
bound workspace MUST remain rejected regardless of repetition.

Only a recognized paid plan discards a pending downgrade. An unrecognized plan
value is absence of evidence rather than evidence that the account is still paid,
so it MUST NOT reset the pending state; otherwise a persistently degraded
upstream could prevent a real expiry from ever converging.

Plan values MUST be compared after normalization, so upstream differences in
letter case or surrounding whitespace MUST NOT change whether an observation
counts toward confirmation.

Confirmation applies only to accounts that are not bound to a workspace. When
the stored account has a `workspace_id`, a usage payload that omits
`workspace_id` cannot establish that it describes that account's slot, so such a
payload MUST NOT downgrade the account's plan regardless of repetition.

Pending observations MUST be persisted in shared storage rather than in process
memory, so that every replica operating against the same database observes and
advances the same sequence for a given account. A `free` observation recorded by
one replica MUST count toward confirmation on any other replica, and a recognized
paid plan observed by one replica MUST discard the pending evidence for all of
them. Persisted evidence MUST NOT reduce the confirmation threshold: a downgrade
is still applied only on the second agreeing observation.

Recording an observation MUST be atomic with respect to concurrent refreshes of
the same account: two refreshes observing `free` MUST advance the count twice
rather than both reading the same prior value and writing the same result.

Pending observations MUST be invalidated when the account's credentials are
replaced. Account identifiers are deterministic, so deleting and re-importing an
account, or reauthenticating it in place, reuses the identifier with new token
material; evidence gathered under the previous credential MUST NOT count toward a
downgrade for the new one, which MUST begin its own count. Evidence MUST also be
removed when the account itself is deleted.

Routine token rotation is not a credential replacement. Refresh tokens rotate on
every successful token refresh, so rotation occurring between two observations
MUST NOT reset the pending count; otherwise an account whose token-refresh
cadence interleaves with usage refresh could have a real expiry postponed
indefinitely.

Security notes: the stored evidence MUST NOT contain usable token material or
any other secret. The persisted credential fingerprint is a non-reversible
digest — an HMAC under a fixed, public, versioned salt — over the account's
stable seat-identity fields (the ChatGPT workspace and principal identifiers,
the email address, and the codex installation id), stored outside the encrypted
token columns. Deriving it involves no decryption, so encryption-key rotation,
re-encryption, or an undecryptable credential row cannot perturb it.

This requirement applies to scheduled usage refresh and to the forced refresh
performed after an operator's Force probe. The confirmation threshold MUST work
with zero configuration and MUST NOT require an operator setting.

#### Scenario: Second consecutive Free observation persists the downgrade

- **GIVEN** an active account with stored `plan_type` `plus` and no `workspace_id`
- **WHEN** background usage refresh returns a payload with `plan_type` `free` and no `workspace_id`
- **AND** a second background usage refresh returns another payload with `plan_type` `free` and no `workspace_id`
- **THEN** the account's stored `plan_type` becomes `free` and the usage sample from the confirming refresh is written

#### Scenario: Intervening paid payload clears the pending downgrade

- **GIVEN** an active account with stored `plan_type` `plus` and no `workspace_id`
- **AND** one workspace-less refresh has reported `plan_type` `free`
- **WHEN** the next workspace-less refresh reports `plan_type` `plus`
- **AND** a later workspace-less refresh reports `plan_type` `free` again
- **THEN** the stored `plan_type` remains `plus` after that later single `free` observation

#### Scenario: Force probe confirms a downgrade on its second observation

- **GIVEN** an active account with stored `plan_type` `pro` and no `workspace_id`
- **WHEN** an operator runs Force probe twice and both refreshes report `plan_type` `free` with no `workspace_id`
- **THEN** the account's stored `plan_type` becomes `free` without reauthentication

#### Scenario: Workspace-bound account is never downgraded by a workspace-less payload

- **GIVEN** an active account bound to `workspace_id` `ws_team` with stored `plan_type` `business`
- **WHEN** repeated usage refreshes return payloads with `plan_type` `free` and no `workspace_id`
- **THEN** the account's stored `plan_type` stays `business` for every observation and no usage mutation is applied

#### Scenario: A degraded payload between two Free observations does not reset confirmation

- **GIVEN** an active workspace-less account with stored `plan_type` `plus`
- **AND** one workspace-less refresh has reported `plan_type` `free`
- **WHEN** the next workspace-less refresh reports an unrecognized `plan_type`
- **AND** a later workspace-less refresh reports `plan_type` `free` again
- **THEN** the account's stored `plan_type` becomes `free`

#### Scenario: Plan casing and surrounding whitespace do not change confirmation

- **GIVEN** an active workspace-less account with stored `plan_type` `plus`
- **WHEN** two consecutive workspace-less refreshes report `plan_type` values that
  normalize to `free` but differ in letter case or surrounding whitespace
- **THEN** the first observation leaves the stored `plan_type` unchanged
- **AND** the second observation persists the downgrade to `free`

#### Scenario: Clearing one account's pending downgrade leaves another's intact

- **GIVEN** two active workspace-less accounts with stored `plan_type` `plus`
- **AND** each has recorded one workspace-less refresh reporting `plan_type` `free`
- **WHEN** the first account's next workspace-less refresh reports a recognized paid plan
- **THEN** the first account's pending downgrade is discarded
- **AND** the second account still persists its downgrade on its own next `free` observation

#### Scenario: Confirmation applies to a refresh performed with an access-token override

- **GIVEN** an active workspace-less account with stored `plan_type` `plus`
- **WHEN** two consecutive refreshes performed with an explicit access-token override
  report `plan_type` `free` with no `workspace_id`
- **THEN** the account's stored `plan_type` becomes `free`

#### Scenario: Confirmation is tracked per account

- **GIVEN** two active workspace-less accounts with stored `plan_type` `plus`
- **WHEN** each account receives exactly one workspace-less refresh reporting `plan_type` `free`
- **THEN** both accounts keep stored `plan_type` `plus`

#### Scenario: Observations split across replicas still confirm the downgrade

- **GIVEN** an active workspace-less account with stored `plan_type` `plus`
- **AND** two replicas operating against the same database
- **WHEN** one replica's workspace-less refresh reports `plan_type` `free`
- **AND** the other replica's next workspace-less refresh also reports `plan_type` `free`
- **THEN** the account's stored `plan_type` becomes `free`

#### Scenario: A paid payload on one replica clears pending evidence for all replicas

- **GIVEN** an active workspace-less account with stored `plan_type` `plus`
- **AND** one replica has recorded a workspace-less refresh reporting `plan_type` `free`
- **WHEN** another replica's workspace-less refresh reports a recognized paid plan
- **AND** the first replica's next workspace-less refresh reports `plan_type` `free` again
- **THEN** the stored `plan_type` remains `plus` after that later single `free` observation

#### Scenario: A single Force probe records durable pending evidence

- **GIVEN** an active workspace-less account with stored `plan_type` `plus`
- **WHEN** an operator runs Force probe once and the payload reports `plan_type` `free`
- **THEN** the pending observation is stored in shared storage with a count of one
- **AND** the stored evidence records the plan value observed and no usable token material
- **AND** the stored evidence is removed once the downgrade is applied

#### Scenario: A replaced credential does not inherit pending evidence

- **GIVEN** an active workspace-less account with stored `plan_type` `plus`
- **AND** one workspace-less refresh has reported `plan_type` `free`
- **WHEN** the account is re-imported or reauthenticated with new token material under the same identifier
- **AND** the next workspace-less refresh reports `plan_type` `free`
- **THEN** the stored `plan_type` remains `plus`
- **AND** the account's stored `plan_type` becomes `free` only on a further `free` observation

#### Scenario: Routine token rotation between observations does not reset confirmation

- **GIVEN** an active workspace-less account with stored `plan_type` `plus`
- **AND** one workspace-less refresh has reported `plan_type` `free`
- **WHEN** a successful token refresh rotates the account's tokens
- **AND** the next workspace-less refresh reports `plan_type` `free`
- **THEN** the account's stored `plan_type` becomes `free`

#### Scenario: Concurrent observations each advance the count

- **GIVEN** an active workspace-less account with stored `plan_type` `plus`
- **WHEN** two refreshes of that account observe `plan_type` `free` concurrently
- **THEN** the recorded observation count reflects both observations rather than one

### Requirement: Default account probe model selection
Account probes without an explicit model MUST use ordered registry selection (`gpt-5.6-luna`, then `gpt-5.5`), separate from Images host selection, requiring nonempty plan visibility and no suppression, with `gpt-5.6-luna` as fallback. Explicit probe models MUST remain unchanged.

#### Scenario: Cold registry prefers the current host
- **WHEN** the registry uses the bootstrap catalog
- **THEN** the internal model is `gpt-5.6-luna`

#### Scenario: Preferred model unavailable in registry
- **WHEN** only `gpt-5.5` has registry plan visibility without suppression
- **THEN** the internal model is `gpt-5.5`

#### Scenario: No candidate qualifies
- **WHEN** neither candidate has plan visibility without suppression
- **THEN** the selected host is `gpt-5.6-luna` and existing downstream error handling applies

### Requirement: Persisted current reset evidence survives a skipped poll

A refresh slice MUST recover only a confirmed retained reset after a freshness skip or poll. Restart and same-window snapshots MUST preserve it. The reset MUST be unexpired, match the latest snapshot within 59 seconds (shared with attempt claims), and meet current plan, availability, state and opt-ins. Failed polls and auth cooldown MUST leave the claim open. All claims MUST prevent repeats across workers and restarts. Skips MUST NOT trigger initial-Free, paid-to-Free or staggered-idle warm-ups.

#### Scenario: Live ingestion wins the write race

- **GIVEN** an eligible account has a retained confirmed reset pair written through live usage ingestion
- **WHEN** the next scheduled poll skips the fresh account
- **THEN** the scheduler attempts one reset-confirmed warm-up for that current window

#### Scenario: Auth cooldown or failed poll leaves the reset unclaimed

- **GIVEN** an eligible account has a retained current reset pair
- **WHEN** its usage poll fails or the account is skipped during auth cooldown
- **THEN** the slice does not create a reset warm-up claim
- **AND** a later freshness skip can still use the pair

#### Scenario: Duplicate observations and restart preserve consumption

- **GIVEN** a reset-confirmed attempt already exists
- **WHEN** duplicate live snapshots, a restarted scheduler or a later poll observes the same reset
- **THEN** no second warm-up attempt or send occurs

#### Scenario: Further live observations preserve the reset pair

- **GIVEN** additional same-window usage snapshots arrive before the scheduler evaluates a confirmed reset
- **WHEN** the scheduler evaluates the current window, including same-window `reset_at` jitter of 6 to 59 seconds
- **THEN** it can recover the earlier consecutive pair without relying on a fixed count of newest rows
- **AND** attempt-claim deduplication applies the same 59-second matching window so later jittered snapshots cannot repeat the warm-up

#### Scenario: Historical evidence does not override current eligibility

- **GIVEN** a retained reset pair exists
- **WHEN** the latest window supersedes that reset, its deadline has expired, current quota is exhausted or below the configured availability gate, or the account opts out
- **THEN** no warm-up is sent from that historical pair

#### Scenario: No transition is invented from incomplete history

- **GIVEN** only an available snapshot or a jitter-only pair remains
- **WHEN** the scheduler evaluates a freshness-skipped account
- **THEN** no reset-confirmed warm-up is sent

#### Scenario: Scheduled resets tolerate missing duration metadata

- **GIVEN** consecutive retained snapshots cross the previous reset deadline and confirm a new available window
- **WHEN** the new snapshot omits duration metadata or its deadline exceeds one nominal window from observation
- **THEN** recovery still evaluates the confirmed pair using the ordinary reset rules

#### Scenario: A delayed deadline stays recoverable after a late restart

- **GIVEN** a confirmed weekly reset has a next deadline one week and 120 seconds after observation
- **AND** subsequent same-window snapshots preserve that identity
- **WHEN** the scheduler restarts one week and 10 seconds after the reset and skips a fresh poll
- **THEN** it still recovers the retained reset pair and attempts one warm-up before the deadline expires

#### Scenario: A live write during a skipped poll does not bootstrap or idle-warm

- **GIVEN** a fresh account has no confirmed reset evidence
- **AND** its scheduled poll skips without writing usage
- **WHEN** a live snapshot arrives after that refresh starts
- **THEN** the snapshot does not trigger initial-Free or staggered-idle warm-up
### Requirement: Recovery baseline selection uses persisted block timestamp precision

Persisted reset-evidence discovery MUST apply the same whole-second post-block boundary as guarded account recovery. A usage sample whose UTC epoch second is equal to or earlier than the persisted `blocked_at` MUST NOT be selected as a recovery baseline. An ineligible same-second sample MUST NOT shadow a later eligible baseline with the same reset deadline. Fractional block-second samples MUST still count toward uniqueness across slots.

#### Scenario: Fractional same-second baseline does not shadow valid weekly recovery
- **GIVEN** a rate-limited account has a future reset deadline and an elapsed minimum cooldown
- **AND** its earliest reset-matching usage sample was recorded fractionally after the start of the `blocked_at` second
- **AND** a later sample in a strictly later UTC epoch second matches the same reset deadline
- **AND** a qualifying adjacent reset transition follows that later baseline and latest usage remains available
- **WHEN** background refresh resolves and reconciles persisted reset evidence
- **THEN** it ignores the same-second sample and selects the later eligible baseline
- **AND** it recovers the account through the existing marker-guarded status transition

#### Scenario: A fractional block-second row identifies a competing slot
- **GIVEN** a strictly later baseline and a qualifying reset transition would otherwise permit recovery
- **AND** another slot has a sample recorded fractionally after the start of the `blocked_at` second with a reset deadline that matches the persisted deadline within the existing tolerance
- **WHEN** background refresh resolves persisted reset evidence
- **THEN** it MUST treat the blocked window as ambiguous and preserve the cooldown

#### Scenario: Same-second evidence alone remains insufficient
- **GIVEN** every usage sample matching the persisted reset deadline is in or before the `blocked_at` second
- **WHEN** background refresh resolves persisted reset evidence
- **THEN** it does not produce recovery evidence for that block
- **AND** a later available-usage sample alone does not override the persisted cooldown

### Requirement: Routed account probe cleanup is bounded

After a routed Force Probe or quota recovery wake, the shared probe transport MUST independently bound response release and client closure to five seconds each. It MUST attempt client closure even if response release times out. A cleanup deadline MUST preserve the observed upstream status and any caller cancellation.

#### Scenario: Routed response release stalls

- **GIVEN** the routed account probe received upstream status headers
- **WHEN** response release exceeds its cleanup deadline
- **THEN** the owning client is still given its own deadline for closure
- **AND** the probe preserves the upstream status for an active caller and propagates cancellation for a cancelled caller

### Requirement: Ordinary refresh preflight may retain an unexpired access token

When an ordinary non-forced freshness preflight for an active account receives
a permanent refresh-credential-only error, it MUST re-read the persisted account
before recovering. It MAY continue the same request using that row's stored
access token only when the row is `reauth_required` and the access token has a
known expiry strictly in the future. The persisted warning MUST match the
refresh error's canonical reason; a synthesized terminal-status error MUST NOT
mask a different session-invalidated warning. The supported refresh-only errors MUST be
`refresh_token_expired`, `refresh_token_reused`, `refresh_token_invalidated`,
`invalid_refresh_token`, and `invalid_grant`.

Recovery MUST NOT clear the refresh warning, rewrite credentials or
`last_refresh`, make an additional upstream probe, or change account ownership.
The upstream resource request MUST still authenticate the token normally.
Forced refresh callers MUST retain the failed refresh result, including when
they share an exchange with a recovering ordinary caller. Transient failures,
unknown or elapsed expiry, missing accounts, paused/deactivated state, and
session/account invalidation MUST NOT qualify for this recovery.

#### Scenario: First request uses the remaining access-token lifetime

- **GIVEN** an active account with stale refresh metadata and an unexpired access token
- **WHEN** ordinary Responses preflight receives `refresh_token_invalidated`
- **THEN** the guarded refresh failure persists `reauth_required`
- **AND** that same request may reach upstream with the stored access token
- **AND** a successful upstream response is returned without changing credentials

#### Scenario: Forced and ordinary callers share only the refresh result

- **GIVEN** ordinary and forced callers sharing one failing refresh exchange
- **WHEN** the ordinary caller can retain an unexpired stored access token
- **THEN** only the ordinary caller recovers
- **AND** the forced caller still receives the permanent refresh failure

#### Scenario: Dashboard and automation use ordinary freshness preflight

- **WHEN** the dashboard reset-credit read or an automation ping starts with an active account whose refresh credential is rejected
- **THEN** it may send the retained access token only to the same account's resource request under the ordinary preflight rules
- **AND** a dashboard reset-credit read whose resource request returns HTTP 401 must surface the forced-refresh failure
- **AND** an automation whose concurrent account update recorded session invalidation must keep that warning and skip dispatch on that account

#### Scenario: No usable stored access token

- **WHEN** the fresh row is absent, not `reauth_required`, or has unknown or elapsed access-token expiry
- **THEN** the ordinary preflight propagates its original refresh failure

#### Scenario: Authentication rejection on an ordinary preflight is authoritative

- **WHEN** an ordinary preflight retained the access token and the resource endpoint rejects it
- **THEN** ordinary preflight recovery MUST NOT return that token as a successful refresh
- **AND** the existing authentication failure or safe failover path applies
- **AND** forced callers, which are excluded from recovery, receive the authentication failure directly

#### Scenario: Non-refresh-credential failures do not qualify

- **WHEN** refresh fails transiently or reports account/session invalidation
- **THEN** the preflight propagates the failure without access-token recovery

### Requirement: Probe completion is opt-in

`POST /api/accounts/{account_id}/probe` MUST accept an optional `mode` restricted
to `wakeup` and `completion`, defaulting to `wakeup`. Omitted mode and explicit
`wakeup` MUST preserve the existing limiter-wakeup behavior and snapshots.
The optional model string MUST be at most 128 characters.

#### Scenario: Legacy wakeup request
- **WHEN** mode is omitted or is `wakeup`
- **THEN** the endpoint preserves the existing wakeup request and snapshot contract

#### Scenario: Oversized model is refused before dispatch
- **WHEN** either mode is requested with a model longer than 128 characters
- **THEN** the endpoint returns HTTP 422 without invoking the probe service

### Requirement: Completion probes use bounded account-specific execution

Completion mode MUST use the normal `stream_responses` HTTP transport with only
the named account's credentials and resolved proxy route. It MUST NOT select
another account. Its fixed minimal request MUST omit unsupported fields and
reasoning/text overrides. Execution time, SSE event size and total stream size
MUST be bounded. Success MUST require `response.completed` on a successful HTTP
response, and resources MUST be closed on every exit.

#### Scenario: Fragmented successful stream
- **WHEN** a completion-mode stream delivers a `response.completed` event across fragmented reads
- **THEN** the result has outcome `completed`, the resolved model and measured latency
- **AND** the upstream stream is closed before the test returns

#### Scenario: HTTP 200 carries a failure
- **WHEN** upstream returns HTTP 200 and then `response.failed`, `response.incomplete` or `error`
- **THEN** the result retains `probeStatusCode` 200 and reports an unsuccessful outcome
- **AND** advisory settlement does not record probe success

#### Scenario: Stream ends or times out
- **WHEN** the stream closes without a terminal event or exceeds its fixed deadline
- **THEN** the result has outcome `incomplete` with a content-free error description
- **AND** resources are released and advisory success is not recorded

#### Scenario: Account proxy route is unavailable
- **WHEN** the selected account's required proxy route cannot be resolved
- **THEN** no upstream request or other-account failover occurs
- **AND** the result reports failure with HTTP status zero

### Requirement: Completion probes expose sanitized diagnostics

Responses MUST retain usage and account snapshots and actual upstream HTTP
`probeStatusCode` (zero without a response). They MUST add optional, nullable
`model`, `outcome` (`completed`, `failed`, `incomplete`), `latencyMs`, `errorCode`
and `errorMessage` fields. Diagnostic fields MUST NOT expose response content,
credentials, proxy addresses or raw exception text.

#### Scenario: Diagnostic response fields
- **WHEN** a completion test finishes
- **THEN** the response includes the resolved model, outcome and measured latency alongside snapshots
- **AND** terminal error descriptions contain only bounded, sanitized diagnostics

### Requirement: Completion error details preserve safe upstream distinctions

Terminal errors MUST preserve safe upstream error codes and sanitized messages
bounded to 512 characters. Sanitization MUST remove access tokens, Bearer
credentials, API keys and JWTs. Non-success HTTP error reads MUST be capped at
64 KiB and MUST NOT expose unstructured response text.

#### Scenario: HTTP 200 distinguishes auth and quota errors
- **WHEN** an HTTP 200 terminal contains error code `token_expired` or `usage_limit_reached`
- **THEN** the result preserves that code and reports outcome `failed`
- **AND** credential-bearing error messages are redacted before returning

#### Scenario: HTTP errors contain a structured code
- **WHEN** a non-success HTTP response contains a structured error within the fixed read limit
- **THEN** the result preserves the actual status and safe upstream error code
- **AND** oversized, unstructured or unreadable bodies use a fixed diagnostic

### Requirement: Completion probe failures do not settle as successes

Failed or incomplete completion tests MUST NOT be recorded as successful advisory
probes, including when the observed upstream HTTP status is 200.

#### Scenario: Incomplete HTTP 200 does not recover advisory health
- **WHEN** an HTTP 200 completion test fails or stops before completion
- **THEN** the endpoint does not record a successful advisory probe
