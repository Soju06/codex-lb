## ADDED Requirements

### Requirement: Draining owner-forward rejection can recover only before dispatch

The origin MAY rebind a pre-dispatch `bridge_drain_active` refusal for a
forwarded session-header or thread-header bootstrap without incoming turn state.
A refusal for an internal parallel fork MUST be preserved. A local claim MUST
NOT replace a live foreign lease. If the lease blocks the claim, the origin MUST
preserve the owner's rejection.

#### Scenario: Pre-dispatch drain rejection rebinds bootstrap request

- **GIVEN** an owner-forward request whose bridge key is a session-header or
  thread-header key and whose incoming headers contain no turn state
- **AND** the target owner rejects it with `bridge_drain_active` before
  dispatching upstream
- **AND** no live foreign lease blocks the local claim
- **WHEN** the origin evaluates local bootstrap recovery
- **THEN** it may create or reuse a local bridge session for the request

### Requirement: Drain recovery refreshes an earlier blocking lease

The origin MUST refresh an earlier blocking lease lookup after receiving an
eligible pre-dispatch drain refusal.

#### Scenario: The owner released its lease during forwarding

- **GIVEN** the origin read a live lease before forwarding an eligible request
- **WHEN** it receives a pre-dispatch drain refusal
- **THEN** it rechecks the lease and permits the claim only when ownership no
  longer blocks recovery and the established continuity context is unchanged

### Requirement: Turn-state requests preserve the drain rejection

A request with an incoming turn-state header MUST preserve the owner's
retryable `bridge_drain_active` envelope, even if durable lookup resolved a
session or thread key or the client sent a fallback header. Input size and an
unattached durable anchor do not establish that a fresh session can replay it.

#### Scenario: Turn-state-only request keeps the retryable drain rejection

- **GIVEN** an owner-forward request whose only bridge identity is a turn-state
  header, whether origin-minted, WebSocket-minted or client-chosen
- **AND** the target owner rejects it with `bridge_drain_active` before
  dispatching upstream
- **WHEN** the origin evaluates local bootstrap recovery
- **THEN** it returns the owner's original `bridge_drain_active` envelope
  instead of a local continuity error

### Requirement: Drain recovery must not replay a continuation or an ambiguous send

Drain rebind MUST require `bridge_drain_active` and proven pre-dispatch
failure. A receiver rejection MUST carry the trusted pre-dispatch refusal
marker. Explicit `previous_response_id` continuations MUST preserve the drain
rejection and MUST NOT enter generic continuation recovery. Bootstrap recovery
for other owner error codes is unchanged.

#### Scenario: Ambiguous drain failure does not rebind

- **GIVEN** an owner-forward request eligible for the bootstrap rebind above
- **AND** the target owner failure is ambiguous or already acknowledged
- **WHEN** the origin evaluates local bootstrap recovery
- **THEN** it does not use the local bootstrap rebind path

#### Scenario: Explicit continuation keeps the owner's drain rejection

- **GIVEN** an owner-forward request with an explicit `previous_response_id`
- **WHEN** the owner returns `bridge_drain_active`
- **THEN** the origin returns the original envelope without attempting generic
  previous-response recovery

### Requirement: Local recovery does not double-reserve API-key quota

Before submitting a locally recovered request, the origin MUST reuse or settle
the original API-key reservation. It MUST NOT hold a second reservation for the
same request.

#### Scenario: Local recovery reuses or settles the reservation before submit

- **GIVEN** a request eligible for local bootstrap recovery with an API-key reservation
- **WHEN** the origin submits it locally
- **THEN** it has reused or settled the original reservation and does not hold two
  reservations for that request

### Requirement: Drain rebind preserves continuity and file ownership

A locally recovered request MUST apply the abandoned-anchor guard before
submission. An input file's required account MUST remain mandatory through
local session creation and reconnect.

#### Scenario: An abandoned delta requires the client to resend history

- **GIVEN** a drain rebind with an abandoned-anchor tombstone
- **WHEN** the input is an unanchored delta
- **THEN** the bridge returns the history-resend error without submitting upstream

#### Scenario: Reconnect preserves a required file account

- **GIVEN** a request with an input file that requires a specific account
- **WHEN** a locally rebound session reconnects
- **THEN** it fails closed when the file's account is unavailable
