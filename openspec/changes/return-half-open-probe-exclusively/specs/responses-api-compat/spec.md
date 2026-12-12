# responses-api-compat delta

## ADDED Requirements

### Requirement: Hard bridge retry-circuit cooldowns use an explicit zero sentinel

For a hard HTTP bridge key, the proxy MUST load an absent or already elapsed
durable `cooldown_until_epoch` as the in-memory `0.0` sentinel. A real future
durable deadline MUST remain an active monotonic cooldown, and durable failure
counts MUST remain available for admission and later recovery decisions.

#### Scenario: Missing durable deadline does not manufacture a probe transition

- **GIVEN** a durable hard-key row whose cooldown deadline is absent, zero, or
  negative
- **WHEN** the row is loaded for retry admission
- **THEN** the local cooldown is `0.0`
- **AND** no half-open lease is created solely because the row was reloaded
- **AND** repeated admissions remain allowed until a real cooldown transition
  occurs

#### Scenario: Elapsed positive durable deadline admits one local probe

- **GIVEN** a durable hard-key row at or above the failure threshold whose
  positive cooldown deadline has elapsed
- **WHEN** concurrent local requests ask for retry admission
- **THEN** the local cooldown remains the `0.0` sentinel
- **AND** exactly one request acquires a process-local half-open lease
- **AND** the other requests are suppressed until that probe settles

### Requirement: Half-open retry probes are exclusive within their owning process

After a hard-key cooldown expires, the proxy MUST admit one process-local
half-open probe until it settles or becomes non-live. Its lease MUST identify
the owning bridge session, token, deadline, and local generation. A return MUST
match all four, leave the durable failure count unchanged, and mark an elapsed
local cooldown for one fresh lease. The durable row MUST provide the
replica-wide count and future cooldown while the lease remains process-local.

#### Scenario: A returned probe remains exclusive without a clock advance

- **GIVEN** a local probe returns on the same monotonic clock tick as its durable load
- **WHEN** later lookups miss or reload the unchanged durable row
- **THEN** the return MUST remain a pending single-flight transition until one fresh local lease consumes it
- **AND** a durable operation started before that return MUST NOT erase the newer transition
- **AND** any stronger future durable cooldown it observes MUST still suppress admission
- **AND** a fresh authoritative durable reset with no active owner MUST still clear the transition
- **AND** a durable operation started before that reset MUST NOT restore the cleared episode, even on the same clock tick
- **AND** a default zero clock without a return MUST NOT manufacture a transition

#### Scenario: Real expiry admits one local probe

- **GIVEN** a hard-key circuit at or above the failure threshold with a real
  cooldown that has elapsed
- **WHEN** concurrent local requests ask for retry admission
- **THEN** one request is admitted and owns a half-open lease
- **AND** another request for the same key is suppressed

#### Scenario: Continuity loss returns only the owning probe

- **GIVEN** session A owns the active half-open lease for a hard key
- **WHEN** session B reports a proxy-side continuity-ownership failure with
  explicit proxy continuity provenance
- **THEN** the active lease remains intact
- **WHEN** session A reports that same continuity loss
- **THEN** the lease is returned as an elapsed cooldown
- **AND** the failure count, last upstream failure detail, and durable row are
  unchanged
- **AND** the next local admission acquires one fresh half-open lease

#### Scenario: Replica-wide durable state and local lease state stay distinct

- **GIVEN** two proxy processes load the same future durable cooldown
- **WHEN** either process asks for admission
- **THEN** both honor the durable cooldown
- **AND** after the durable deadline has elapsed, each process may manage only
  its own process-local half-open lease

#### Scenario: Reloading durable state does not supersede an active probe

- **GIVEN** a local half-open probe is active
- **WHEN** a newer durable reset or lower failure count arrives
- **THEN** the local lease and failure fence MUST remain active until the probe settles
- **AND** a newer durable reset MUST clear stale local detail only with no active local probe

### Requirement: Bounded retirement replaces non-live half-open probes

When an owning request stays pending after both its local lease window and
`bridge_request_deadline` elapse (or its session closes, enters terminal
settlement, or leaves pending tracking), the owner is treated as non-live and
admission MAY install a replacement probe without waiting for terminal
settlement. Live pending probes MUST remain exclusive and renew through
`bridge_request_deadline`, and stale probe generations MUST NOT mutate
replacement probe state.

#### Scenario: A live probe outlives the default lease window

- **GIVEN** a session owns a half-open probe whose request has attempted
  `response.create` and remains pending
- **AND** the request has not entered terminal settlement
- **AND** its `bridge_request_deadline` is later than the default half-open lease window
- **WHEN** the default lease window elapses
- **THEN** the owning session remains the exclusive local probe owner
- **AND** the lease is renewed through the request deadline
- **AND** a sibling admission remains suppressed

#### Scenario: Late completion cannot clear a replacement probe

- **GIVEN** a half-open probe settles after its local lease was replaced by a
  newer probe for the same hard key
- **WHEN** the old completion or other settlement reaches the circuit
- **THEN** it MUST carry the durable episode and local generation captured at admission
- **AND** the circuit MUST ignore it because the generation is stale
- **AND** the replacement probe and its failure fence remain active

#### Scenario: Bounded retirement replaces a probe past its request deadline

- **GIVEN** a session owns a half-open probe whose request has attempted
  `response.create` and remains pending without entering terminal settlement
- **WHEN** both its local half-open lease window and its `bridge_request_deadline`
  have elapsed
- **THEN** the probe owner is treated as non-live
- **AND** the next local admission MAY install a replacement probe with a new
  process-local generation without waiting for the old request's terminal
  settlement
- **AND** any subsequent settlement from the retired owner MUST still carry its
  captured generation and leave the replacement probe intact

## MODIFIED Requirements

### Requirement: Proxy continuity reset teardown is ordered and cancellation-safe

A proxy-owned reset MUST hold session lifecycle ownership while detaching the
session from routing and disarming all pending response-create attempts. It MUST
return the probe only once both are complete, then settle pending requests and
close the session through cancellation-shielded cleanup. This order also applies
when in-place reconnect cannot find its required continuity owner.

#### Scenario: Ordinary reconnect selection failure does not invent owner loss

- **GIVEN** a pending request has no required continuity owner
- **WHEN** reconnect exhausts selection
- **THEN** the downstream terminal MUST retain the ordinary selection error, such as `no_accounts`
- **AND** pending requests MUST NOT be settled as `previous_response_owner_unavailable`
- **AND** failed handoff and reader retirement MUST still release session resources

#### Scenario: A required continuity owner is unavailable during reconnect

- **GIVEN** in-place reconnect requires the continuity owner
- **WHEN** selection returns explicit `continuity_owner_unavailable`
- **THEN** selection MUST enter terminal cleanup even if the message contains a retry hint
- **AND** the request MUST neither wait for another attempt nor dispatch on another account
- **AND** the detached session MUST complete cancellation-deferred transport, reader,
  pending-request, and handoff cleanup before returning the typed error
- **AND** account-lease release failure MUST NOT replace the typed error
- **AND** transient `hard_affinity_saturated` and local-capacity recovery rules MUST still apply to those cases

#### Scenario: Reader-origin owner loss cannot await its own caller

- **GIVEN** the registered upstream reader reconnects and its required owner is unavailable
- **WHEN** cancellation-deferred owner-loss cleanup closes the session
- **THEN** cleanup MUST NOT cancel or await the reader that is awaiting that cleanup
- **AND** pending requests MUST receive the typed owner-unavailable terminal and resource cleanup MUST complete
- **AND** cleanup invoked by a different task MUST still cancel and await the foreign reader

#### Scenario: Cleanup and probe expiry follow injected time

- **GIVEN** a bridge service with an injected clock and scheduler
- **WHEN** a cancelled admission returns its probe or a retained lease is retried
- **THEN** all cleanup tasks are owned by that scheduler
- **AND** cancelled admission handback and eligible retirement finish before
  the caller observes its original terminal result
- **AND** the service's clock MUST govern retry-circuit deadlines, including probe expiry and renewal
- **AND** expiry and renewal do not wait for wall-clock time
- **AND** injected time MUST preserve cancellation deferral and typed-error precedence
- **AND** stale generations cannot release a replacement probe

#### Scenario: Reset teardown cannot manufacture a circuit strike

- **GIVEN** a proxy-owned continuity reset has an active half-open probe and
  pending response-create attempts
- **WHEN** the reset runs
- **THEN** the session is detached and its attempts are disarmed before the
  probe is returned
- **AND** a late submit MUST NOT append an undisarmed attempt between disarm and detach
- **AND** reader teardown classifies those attempts as settled rather than eligible
- **AND** cancellation does not leave the session registered or the probe
  owner unresolved

#### Scenario: Retained account lease release is retried after transport close

- **GIVEN** detached session cleanup closes the upstream transport successfully
  but account-lease release fails
- **WHEN** an explicit cleanup pass for that account runs later
- **THEN** each failed lease handle MUST remain attached and be retried once per cleanup attempt
- **AND** the detached session MUST remain discoverable until all retained releases succeed
- **AND** concurrent cleanup passes for one session MUST share the same close/release task

#### Scenario: Level cancellation during admission handback

- **GIVEN** an undispatched submit owns an admission preregistration and a
  half-open probe
- **WHEN** an active cancellation scope interrupts it while the pending lock
  is contended
- **THEN** cancellation-deferred cleanup MUST return both registrations and
  finish any newly eligible retirement before propagating the original result

#### Scenario: A retained lease belongs to a replacement account

- **GIVEN** a closed detached session for account A retains a failed lease release
  for account B after reconnect
- **WHEN** explicit cleanup for B runs
- **THEN** it MUST find and retry the retained B lease
- **AND** it MUST preserve unrelated live session resources and single-flight
  cleanup ownership

#### Scenario: A bounded sweep cannot abandon retained ownership

- **GIVEN** a detached session retains a failed replacement-account lease release
  and another task holds its pending lock beyond the per-request sweep bound
- **WHEN** the sweep skips that session
- **THEN** the retained lease and detached tracking MUST remain unchanged
- **AND** after the lock is released a later sweep and concurrent account cleanup
  MUST share one lease retry without repeating transport closure

#### Scenario: Bounded retirement preserves live turn owners

- **GIVEN** an otherwise drained detached session has an admission waiter or a
  foreign unanchored handoff reservation
- **WHEN** the per-request sweep obtains its pending lock
- **THEN** it MUST preserve the session and its account lease until that owner
  releases ownership
- **AND** mandatory admission, probe-return, and close cleanup MUST retain the
  lifecycle owner's unbounded pending-lock wait

### Requirement: Retry-circuit failure accounting distinguishes proxy continuity loss

Explicit proxy-owned continuity loss MUST NOT increment or persist retry
failures, including `continuity_owner_unavailable`,
`previous_response_owner_unavailable`, `bridge_owner_unreachable`, and
`bridge_instance_mismatch`. Eligible upstream `stream_incomplete`,
`stream_idle_timeout`, and `clean_close` failures MUST still be counted and
persisted. Existing anchor replay and error-provenance rules MUST still apply.

#### Scenario: A stale probe failure cannot invalidate its replacement

- **GIVEN** a probe has entered terminal settlement and a replacement probe has
  subsequently claimed a different process-local lease generation
- **WHEN** the old probe reports a genuine upstream failure
- **THEN** the old failure MUST NOT change the retry-circuit count, cooldown,
  durable episode, replacement owner, or replacement lease
- **AND** terminal delivery and account settlement for the old request MUST
  still complete
- **AND** the replacement's successful completion MUST remain eligible to
  settle its captured episode and generation
- **AND** current-generation probe failures and ordinary non-probe failures
  MUST retain their existing eligible attempt-scoped accounting

#### Scenario: Existing circuit eligibility and continuity provenance remain enforced

- **GIVEN** an otherwise eligible eventless upstream attempt
- **WHEN** its terminal carries an explicit `stream_incomplete` response error
- **THEN** the proxy MUST record that detail through the existing attempt-scoped
  retry-circuit failure path
- **AND** accounting MUST require a hard-affinity bridge key, a pending request,
  and no prior response event for that attempt
- **AND** idle, post-response, internal prewarm, request-log-skipped,
  safe-replay-held, disarmed, and already-recorded attempts MUST NOT add another
  retry-circuit failure
- **AND** proxy continuity-loss details and raw or client-supplied
  `previous_response_not_found` or `bridge_previous_response_not_found` details
  MUST neither increment nor persist the retry circuit
- **AND** a rejected anchor MAY return the active local probe as continuity-
  neutral only when the request state explicitly proves that the proxy injected
  that anchor
- **AND** downstream terminal payload and account-health treatment MUST remain
  unchanged

#### Scenario: Proxy continuity loss is neutral

- **GIVEN** an eligible local half-open probe
- **WHEN** the proxy loses continuity ownership and the request carries
  explicit proxy continuity provenance
- **THEN** the circuit count does not increase
- **AND** the owner lease is returned when the reporting session owns it

#### Scenario: Client previous-response rejection does not strike the circuit

- **GIVEN** an eligible local half-open probe
- **WHEN** the upstream rejects a raw or client-supplied
  `previous_response_not_found` anchor without proxy continuity provenance
- **THEN** the retry-circuit failure count is unchanged
- **AND** no retry-circuit failure row is persisted
- **AND** the active half-open lease remains owned by its original probe

#### Scenario: Genuine upstream failure still opens the circuit

- **GIVEN** two eligible eventless upstream failures for one hard key
- **WHEN** each failure is recorded
- **THEN** the circuit reaches its configured threshold and suppresses later
  admissions with a real cooldown
