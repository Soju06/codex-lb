# Design

The WebSocket loop keeps a single deferred `_PreparedWebSocketRequest` slot.
Preparation and API-key reservation happen once. Admission runs as an owned task
when an upstream reader is active, and the scheduler waits for either admission
or reader completion.

If the reader completes with a replay, the admission task is cancelled and
awaited when necessary. A completed admission is released before the prepared
request is deferred. The outer loop then selects the replay branch first. After
that replay has been sent and completed, the deferred request is selected without
re-preparation or a second reservation and re-enters admission normally.

The deferred slot is settled during WebSocket scope cleanup. Reservation release
and response-create gate release are independent cleanup actions so one failure
does not orphan the other.
