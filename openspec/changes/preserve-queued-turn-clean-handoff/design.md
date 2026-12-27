# Design

The WebSocket loop keeps a single deferred `_PreparedWebSocketRequest` slot.
Preparation and API-key reservation happen once. Admission runs as an owned task
when an upstream reader is active, and the scheduler waits for either admission
or reader completion.

If the reader completes with a replay, the admission task is cancelled and
awaited when necessary. A completed admission is released before the prepared
request is deferred. The loop sends the replay first, then resumes admission for
the prepared request with its original reservation and heartbeat. The upstream
acknowledges the replay with `response.created`, which releases the gate. The
queued request can then proceed while the replay is still streaming.

The deferred slot is settled during WebSocket scope cleanup. Reservation release
and response-create gate release are independent cleanup actions so one failure
does not orphan the other.
