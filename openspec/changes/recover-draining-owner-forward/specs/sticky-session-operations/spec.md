## ADDED Requirements

### Requirement: Draining owner-forward rejection can recover only before dispatch

The origin MAY rebind an owner-forwarded HTTP bridge bootstrap request only
after a pre-dispatch `bridge_drain_active` rejection. The bridge key MUST be a
session-header or thread-header key, or a turn-state-header key backed by a
session or thread header that the local creator can use as a fallback.

#### Scenario: Pre-dispatch drain rejection rebinds bootstrap request

- **GIVEN** an owner-forward request whose bridge key is a session-header or
  thread-header key, or a turn-state-header key with a session or thread header
  fallback
- **AND** the target owner rejects it with `bridge_drain_active` before
  dispatching upstream
- **WHEN** the origin evaluates local bootstrap recovery
- **THEN** it may create or reuse a local bridge session for the request

### Requirement: Turn-state recovery requires a fallback header

A turn-state key without a session or thread fallback MUST preserve the owner's
retryable `bridge_drain_active` envelope. The origin MUST classify generated
versus explicit turn state from recorded provenance, not the value's prefix.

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
