## ADDED Requirements

### Requirement: Live queue writes do not spawn per-event tasks

The shared HTTP bridge reader MUST publish live events synchronously without
waiting for downstream capacity or creating per-event tasks. An accepted
payload reservation MUST be owned by its queue until consumption or discard.
A rejected payload MUST NOT retain any byte reservation.

#### Scenario: Shared reader publishes without blocking

- **GIVEN** a live event fits the request and process budgets
- **WHEN** the upstream reader publishes the event
- **THEN** the event becomes available without spawning a task
- **AND** dequeue releases its payload reservation exactly once

### Requirement: Live queue reads do not spawn per-event tasks

Buffered and waiting HTTP-bridge live event reads MUST use the consumer task
without creating child tasks for item, terminal, revocation, or timeout signals.
Cancellation before consumption MUST leave an arriving event in the queue.
If a read deadline races an already-buffered event, the reader MUST return
that event before reporting the timeout.

#### Scenario: Waiting consumer receives an event

- **GIVEN** a live queue is empty and its consumer awaits the next event
- **WHEN** a producer publishes a live event or ordered terminal sequence
- **THEN** the consumer wakes without per-event child tasks
- **AND** cancellation before consumption leaves the payload and byte credit owned by the queue

#### Scenario: Timeout cancellation retains a raced event

- **GIVEN** a live event becomes available while the stream reconciles a keepalive timeout
- **WHEN** timeout cleanup cancels the pending queue read
- **THEN** the event is either returned by that completed read or remains queued for the next read
- **AND** the event payload byte reservation is released exactly once when the consumer receives it

### Requirement: HTTP bridge live event buffering is bounded

Each live HTTP-bridge Responses request MUST bound retained event payload
bytes independently of the process-wide budget. Overflow MUST revoke only
the affected request and release the shared reader immediately. An
unpressured queue MUST deliver events in order. Explicit detachment MAY
discard unread events and MUST release their reservations.

#### Scenario: Paced consumer preserves delivery

- **GIVEN** a downstream consumer keeps pace with upstream events
- **WHEN** Responses events are relayed
- **THEN** the consumer receives the events in order through terminal and EOS
- **AND** persistence, settlement, logging, and cleanup continue

### Requirement: Process-wide live byte reservations are bounded

The sum of retained live event payload bytes across HTTP-bridge queues,
MUST stay within the fixed internal 256 MiB
budget. A payload MUST reserve its UTF-8 byte length before enqueue and
release it on dequeue or abandonment. Exhaustion MUST revoke only the
affected queue. The service MUST record pressure without exposing payload
content or adding an operator setting.

#### Scenario: Process byte budget fails closed

- **GIVEN** multiple live HTTP-bridge queues have retained payloads near the fixed process budget
- **WHEN** another payload cannot reserve its UTF-8 byte length
- **THEN** only the affected queue revokes producers and does not retain the rejected payload
- **AND** the retained payloads remain accounted until their queues dequeue them
- **AND** settlement, persistence, logging, and cleanup continue without an operator-configurable memory knob

### Requirement: Live byte-budget revocation has an explicit terminal result

An attached stream whose live byte budget rejects a payload MUST deliver
its retained prefix and one failure with `upstream_unavailable`. HTTP 503
is allowed only before the route emits its first SSE event. A revoked queue
MAY ignore subsequent upstream failure publication. A pre-consumer queue
MAY be discarded only after explicit detachment or proof that no delayed
generator can attach. Such a queue MAY return only EOS.

#### Scenario: Budget revocation has one explicit terminal result

- **GIVEN** an HTTP-bridge stream has an attached downstream SSE consumer
- **WHEN** a live event cannot reserve bytes from the process-wide budget
- **THEN** the stream emits one `response.failed` event with `upstream_unavailable` (or returns HTTP 503 when HTTP errors are propagated)
- **AND** a later upstream `response.failed` event is not required to be delivered through the revoked queue
- **AND** the rejected payload and any unread queue bytes are released during cleanup

#### Scenario: Budget failure after stream commitment stays in SSE

- **GIVEN** an HTTP bridge route that propagates pre-stream failures as HTTP errors
- **AND** the route has already emitted at least one SSE event
- **WHEN** the process-wide live-event byte budget rejects a later event
- **THEN** the committed stream emits one `response.failed` event with `upstream_unavailable`
- **AND** the stream ends without raising a route-level HTTP 503

### Requirement: Live delivery failures preserve the retained prefix and cleanup

An enqueue deadline that rejects a payload MUST preserve the prefix,
`request_timeout`, and EOS, even after producer revocation. The byte-budget
failure MAY replace that error if it cannot fit. Expiry while adding only EOS
MUST preserve the accepted terminal and append EOS. Revocation MUST permit
durable persistence, reservation settlement, request logging, and cleanup.

#### Scenario: Terminal flush rejects deferred output at the live byte cap

- **GIVEN** an attached consumer is paused and a terminal frame flushes more deferred reasoning events than its finite queue can retain
- **WHEN** a deferred payload exceeds the request byte cap
- **THEN** the producer and its owned tasks finish without another downstream read
- **AND** the consumer receives the retained prefix followed by a delivery failure and EOS, not successful completion
- **AND** terminal persistence, settlement, and queue byte release still complete

#### Scenario: Owner recovery closes an attached child stream

- **GIVEN** owner-forward recovery is yielding an attached local child stream while completion owns its queue
- **WHEN** the downstream caller closes the owner-recovery stream
- **THEN** the wrapper MUST await the child stream's closure before its outer detachment
- **AND** child cleanup MUST revoke downstream delivery without relying on asynchronous-generator garbage collection

### Requirement: Failure finalization does not wait for live queue capacity

An attached stream MUST receive its buffered events followed by the
ordered terminal failure and EOS. Publishing that terminal MUST NOT await
capacity or hold session lifecycle ownership against a later request.

#### Scenario: Failure finalization does not wait for an attached consumer

- **GIVEN** an attached downstream consumer has stopped reading and its live queue is full
- **WHEN** websocket failure finalization publishes the request's terminal failure
- **THEN** finalization releases session lifecycle ownership without waiting for the consumer to drain a slot
- **AND** a later request can enter the session lifecycle section
- **AND** the stalled consumer later receives every buffered event before the terminal failure and end marker

### Requirement: Completed replay retains its separate durable spool budget

Completed replay remains byte-bounded under its durable spool contract.
Aggregate replay bytes and total process memory are outside the live event
budget. Finite startup buffering MUST hold the selected replay and EOS
without waiting for a consumer that has not started.

#### Scenario: Durable replay starts without a live consumer

- **GIVEN** a completed durable operation has a replayable byte-bounded event transcript
- **WHEN** HTTP-bridge submission selects that replay before the downstream consumer loop starts
- **THEN** the finite replay queue accepts the selected transcript and end marker without deadlock
- **AND** the downstream consumer receives the complete replay in order

### Requirement: Live event overflow terminates only the affected request

Overflow MUST publish the retained prefix followed by one
`response.failed` with `upstream_unavailable` and EOS. It MUST NOT replace
the failure with later success, close the shared session, or change upstream
persistence and settlement ownership.

#### Scenario: Full live queue does not block a healthy same-session sibling

- **GIVEN** requests A and B share an upstream session with future deadlines
- **WHEN** A's next live event exceeds its retained-byte cap
- **THEN** the reader continues processing B without waiting for A to read
- **AND** B completes successfully
- **AND** A receives its preserved prefix, explicit failure, and EOS
- **AND** consuming or discarding A's queue releases all of its reservations
