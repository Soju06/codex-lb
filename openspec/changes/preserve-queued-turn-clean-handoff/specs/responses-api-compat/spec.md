## ADDED Requirements

### Requirement: Native WebSocket replay precedes a queued response.create

For a direct Responses WebSocket, when an upstream reader completes with a
pre-`response.created` replay while a newer request is waiting for
response-create admission, the proxy MUST cancel or finish the losing admission
wait, retain exactly one already-prepared newer request, and dispatch the replay
before resuming admission for that newer request. The retained request MUST NOT
be prepared, reserved, heartbeated, or sent a second time.

#### Scenario: A clean close does not time out the queued turn

- **GIVEN** turn A owns response-create admission and the client queues turn B
- **WHEN** the upstream closes cleanly before A emits `response.created`
- **THEN** A is replayed first on the replacement upstream
- **AND** B is admitted and sent after A completes
- **AND** B does not receive `response_create_gate_timeout`

#### Scenario: Admission cancellation settles the deferred request

- **GIVEN** turn B has an API-key reservation and is waiting for the shared
  response-create gate
- **WHEN** the reader exposes A's replay or the WebSocket scope is cancelled
- **THEN** the admission task is cancelled or observed
- **AND** B's reservation, heartbeat, gate ownership, and deferred slot are
  released exactly once
- **AND** no second upstream send is started for B
