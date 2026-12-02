## ADDED Requirements

### Requirement: Live queue writes do not spawn per-event tasks

HTTP-bridge live writes MUST wait for queue capacity in the producer task
without child enqueue, revocation, or cleanup tasks. A blocked payload MUST
retain one producer-owned process-wide byte reservation until enqueued or the
wait ends. Cancellation or revocation before enqueue MUST release it
synchronously. A producer cancelled after a capacity wakeup MUST NOT insert
its payload or strand another producer.

#### Scenario: Blocked producer resumes without child tasks

- **GIVEN** a live queue is full and a producer waits with a reserved payload
- **WHEN** its consumer drains a slot
- **THEN** the producer enqueues that payload without spawning a child task
- **AND** dequeue releases its byte reservation exactly once

#### Scenario: Cancellation races a capacity wakeup

- **GIVEN** multiple producers are waiting on a full live queue
- **WHEN** a slot is drained and one awakened producer is cancelled before enqueue
- **THEN** its payload reservation is released without inserting the payload
- **AND** another waiting producer can use the available slot

#### Scenario: Repeated cancellation releases a blocked reservation

- **GIVEN** a live-event producer whose payload reservation is waiting on a full queue
- **WHEN** cancellation is requested repeatedly before the producer resumes
- **THEN** the producer releases the blocked payload reservation without an asynchronous cleanup wait
- **AND** cancellation propagates only after the process-wide byte budget reflects that release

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

Each admitted HTTP-bridge Responses request MUST use a finite-capacity live
event queue. When an attached consumer's queue is full, the live relay MUST
wait for downstream capacity, preserve event order, and retain attached
events. After stall expiry or byte-budget revocation, the retained-prefix and
explicit failure requirements apply. Downstream detachment or cancellation
MUST release blocked producers and their byte reservations.

#### Scenario: Paused consumer backpressures the live relay

- **GIVEN** an HTTP-bridge request with an attached downstream SSE consumer
- **WHEN** the consumer pauses long enough for the live event queue to reach capacity
- **THEN** the next live upstream enqueue waits without growing the queue beyond its finite capacity
- **AND** resuming the consumer delivers every event in order through the terminal event and end marker

#### Scenario: Paced consumer preserves delivery

- **GIVEN** an HTTP-bridge request whose downstream consumer keeps pace with upstream events
- **WHEN** ordinary and terminal Responses events are relayed
- **THEN** every event is delivered in upstream order
- **AND** reservation settlement, request logging, and request/session cleanup complete under their existing ownership rules

#### Scenario: Detached consumer releases a blocked producer

- **GIVEN** an HTTP-bridge live event enqueue is waiting because its downstream queue is full
- **WHEN** the downstream stream disconnects or is cancelled
- **THEN** the waiting enqueue and every enqueue-owned task terminate without requiring another consumer read
- **AND** terminal persistence, durable spool state, request logging, reservation settlement, and bridge cleanup remain able to complete

### Requirement: Process-wide live byte reservations are bounded

The sum of retained live event payload bytes across HTTP-bridge queues,
including blocked producers, MUST stay within the fixed internal 256 MiB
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

#### Scenario: Terminal flush loses deferred output at the enqueue deadline

- **GIVEN** an attached consumer is paused and a terminal frame flushes more deferred reasoning events than its finite queue can retain
- **WHEN** a deferred payload enqueue reaches the request deadline before the consumer resumes
- **THEN** the producer and its owned tasks finish without another downstream read
- **AND** the consumer receives the retained prefix followed by a timeout failure and EOS, not successful completion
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

### Requirement: Continuous live delivery stall terminates only the affected request

An attached request stalled on a full queue MUST stop waiting at a finite
per-request stall bound independent of its request deadline. It MUST release
the shared reader and blocked reservation while preserving healthy
siblings, buffered bytes, and settlement ownership. The delayed consumer
MUST receive the retained prefix, explicit failure and EOS. Expiry of EOS
alone MUST preserve an accepted terminal and append EOS.

#### Scenario: Paused delivery releases a healthy same-session sibling

- **GIVEN** attached requests A and B share an upstream session and both request deadlines are later than A's delivery-stall bound
- **AND** A's live queue is full and its next payload blocks the shared reader
- **WHEN** A reaches the continuous delivery-stall bound without another downstream read
- **THEN** A's blocked enqueue returns and its blocked-payload reservation is released
- **AND** B's queued upstream events progress to successful completion before either request deadline
- **AND** A later receives its retained prefix followed by failure and EOS
- **AND** A's retained byte reservations are released on consumption or explicit abandonment
- **AND** upstream terminal persistence and API-key settlement complete exactly once under their existing ownership

## MODIFIED Requirements

### Requirement: Responses WebSocket preserves bidirectional transport semantics

The Responses WebSocket relay MUST preserve ordered text and binary messages, selected subprotocol response metadata, close codes, and terminal error delivery across its downstream and upstream boundaries. Except for HTTP-bridge upstream WebSockets, which MUST use the bounded-delivery compatibility fallback until native per-stream flow control and cancellation are proven, direct and account-routed upstream connections MUST use native Codex-family WebSocket egress when the fixed helper is available before dispatch, while Python MUST retain route-aware endpoint selection, fallback safety, metadata, and cleanup. Ping and pong control frames MUST remain transport-owned and MUST NOT surface as application events. A frame whose native send acknowledgement is ambiguous or failed MUST NOT be replayed.

#### Scenario: Native direct relay preserves frames

- **GIVEN** a direct or account-routed Responses WebSocket uses the native helper
- **WHEN** text and binary frames travel in both directions
- **THEN** their type, payload, and ordering are preserved
- **AND** control ping and pong frames are handled below the application relay

#### Scenario: Native direct relay preserves terminal close

- **WHEN** the native upstream sends a close frame
- **THEN** the relay observes its close code and reason
- **AND** the native connection is removed from the helper's active registry

#### Scenario: Ambiguous native frame send fails closed

- **GIVEN** a downstream `response.create` frame is dispatched to the helper
- **WHEN** acknowledgement fails because the helper or connection closes
- **THEN** the turn surfaces a terminal transport failure
- **AND** the frame is not resent on another transport
