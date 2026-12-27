# Preserve queued turns across clean WebSocket handoff

## Why

A direct Responses WebSocket can receive a newer `response.create` while the
upstream reader is finishing an earlier pre-`response.created` turn. The reader
stores that earlier turn as a transparent replay, but response-create admission
waits on a gate still owned by the replay. The main loop then waits for the
admission timeout before it can dispatch the replay, causing the newer turn to
receive a local timeout and leaving the client waiting.

## What changes

The direct WebSocket loop coordinates response-create admission with completion
of the current upstream reader. When the reader exposes a replay, the loop
cancels the losing admission wait, retains one already-prepared newer request,
dispatches the replay first, and resumes admission for the retained request.
Reservation, heartbeat, gate, and cancellation cleanup remain owned by the
request state and run exactly once.

## Scope

This change is limited to native Responses WebSocket handoff ordering. It does
not alter raw HTTP routing, account selection, replay eligibility, or event
schemas.
