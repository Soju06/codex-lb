# account-routing Delta

## MODIFIED Requirements

### Requirement: Upstream rate and quota penalties are account-scoped by default

When upstream returns rate-limit or quota-exhaustion evidence for a selected account, the proxy MUST apply that penalty to the selected upstream account identity. The proxy MUST NOT invent model-scoped, transport-scoped, or request-kind-scoped upstream cooldown semantics unless upstream documentation or captured upstream response metadata proves that narrower upstream scope.

Upstream `rate_limit_exceeded` and `usage_limit_reached` responses MUST retain the account's rate-limit classification and persisted reset deadline. This retention obligation applies to every penalty write path, including a penalty whose account-health write is deferred until the request's API-key reservation settles: the queued penalty MUST keep the deadline observed at rejection time — a valid absolute `resets_at` verbatim, and a relative `resets_in_seconds` frozen into an absolute deadline against the rejection-time clock — so the settlement-time write persists that deadline instead of a no-metadata fallback deadline. A relative duration MUST NOT be carried across the defer: re-anchoring it at application time would extend the hold by the whole settlement delay and could resurrect an already-elapsed hold as a new one. A frozen relative deadline MUST be bounded by the maximum rate-limit reset horizon, so a duration at or near that horizon MAY be clamped up to one second earlier than the observed duration; clamping MUST NOT extend the deadline past the observed horizon, and this clamp is the single permitted exception to rounding a frozen deadline up. A frozen deadline that has already elapsed when the settlement-time write applies it falls back to the no-metadata cooldown: the retention obligation covers deadlines still in the future at application time, and an elapsed deadline MUST NOT be re-anchored or resurrected as a new hold. Early recovery from usage evidence MUST require available quota, not freshness alone: the primary sample MUST report less than 100% usage, or its reset MUST have elapsed with a newer available long-window sample. An applicable exhausted long-window sample MUST NOT clear the rate-limit hold. Peer replicas without runtime evidence of the current block MUST continue to honor the persisted deadline. These recovery rules MUST NOT change pre-visible failover eligibility or the upstream error code surfaced to the client.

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

#### Scenario: Deferred keyed health penalties keep the upstream reset deadline

- **GIVEN** a keyed pre-created request whose API-key reservation is still open
- **AND** upstream returns `usage_limit_reached` with reset metadata for the selected account
- **WHEN** the proxy queues the account-health penalty for post-settlement application
- **THEN** the queued penalty retains the deadline observed at rejection time (a valid absolute `resets_at`, or a relative `resets_in_seconds` frozen to an absolute deadline)
- **AND** the settlement-time write persists that same deadline instead of the no-metadata fallback cooldown, even when settlement happened after the rejection
- **AND** valid reset metadata takes precedence over a retry duration in the error message
- **AND** a future frozen deadline caps the replica-local fallback cooldown
- **AND** an already-elapsed frozen deadline falls back to the no-metadata cooldown instead of starting a new hold

#### Scenario: Deferred keyed health penalties retain a message-only retry duration

- **GIVEN** a keyed pre-created request whose API-key reservation is still open
- **AND** the upstream rate-limit rejection has a valid retry duration in its message and no usable reset metadata
- **WHEN** the proxy queues the account-health penalty for post-settlement application
- **THEN** the queued penalty MUST freeze that duration against the rejection-time clock using the same bounds and rounding as relative reset metadata
- **AND** settlement MUST apply the frozen deadline while it remains in the future
- **AND** settlement after the deadline MUST use the no-metadata cooldown without reinterpreting the message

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
