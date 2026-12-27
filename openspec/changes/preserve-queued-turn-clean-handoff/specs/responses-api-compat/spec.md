## ADDED Requirements

### Requirement: Native WebSocket replay precedes a queued response.create

For a direct Responses WebSocket, when an upstream reader completes with a
pre-`response.created` replay while a newer request is waiting for
response-create admission, the proxy MUST cancel or finish the losing admission
wait, retain exactly one already-prepared newer request, and dispatch the replay
before resuming admission for that newer request. The proxy MUST reuse the
prepared request and its reservation without starting a second heartbeat or
dispatching the queued request twice.

#### Scenario: A clean close does not time out the queued turn

- **GIVEN** turn A owns response-create admission and the client queues turn B
- **WHEN** the upstream closes cleanly before A emits `response.created`
- **THEN** A is replayed first on the replacement upstream
- **AND** B keeps its existing reservation and heartbeat during the replay
- **AND** once the upstream acknowledges A with `response.created`, B can be
  admitted and sent without waiting for A's `response.completed`
- **AND** B does not receive `response_create_gate_timeout`

#### Scenario: WebSocket cancellation settles the deferred request

- **GIVEN** turn B holds an API-key reservation while A is replayed
- **WHEN** the WebSocket session is cancelled while B is deferred or waiting
  for admission to resume
- **THEN** the proxy cancels and awaits any pending admission task
- **AND** it clears the deferred slot, stops B's heartbeat and releases B's
  reservation and any gate it holds exactly once
- **AND** B is never sent upstream
