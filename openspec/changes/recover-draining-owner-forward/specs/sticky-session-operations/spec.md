## ADDED Requirements

### Requirement: Draining owner-forward rejection can recover only before dispatch

The origin MAY rebind an owner-forwarded HTTP bridge bootstrap request only
after a pre-dispatch `bridge_drain_active` rejection. The bridge key MUST be a
session-header or thread-header key, and the incoming request MUST NOT carry a
turn-state header.
The origin MUST preserve the owner's rejection while a foreign lease blocks
takeover, including when the local claim loses a race to a foreign owner.

#### Scenario: Pre-dispatch drain rejection rebinds bootstrap request

- **GIVEN** an owner-forward request whose bridge key is a session-header or
  thread-header key and whose incoming headers contain no turn state
- **AND** the target owner rejects it with `bridge_drain_active` before
  dispatching upstream
- **WHEN** the origin evaluates local bootstrap recovery
- **THEN** it may create or reuse a local bridge session for the request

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

The origin MUST NOT use this draining-owner bootstrap rebind for an ambiguous
dispatch, a request with `previous_response_id`, or a failure whose public code
does not prove draining-owner rejection. Existing bootstrap recovery for other
owner failure codes is unchanged. An explicit previous-response continuation
rejected with `bridge_drain_active` MUST preserve the owner's original envelope
and MUST NOT enter generic previous-response recovery.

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
