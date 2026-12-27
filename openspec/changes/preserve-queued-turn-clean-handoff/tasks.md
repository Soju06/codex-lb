## 1. Native WebSocket handoff

- [x] 1.1 Coordinate response-create admission with the active upstream reader.
- [x] 1.2 Retain one prepared queued request and replay the earlier request first.
- [x] 1.3 Settle deferred reservation, heartbeat, gate, and admission tasks on
  failure or cancellation.

## 2. Regression coverage

- [x] 2.1 Add a real `/backend-api/codex/responses` WebSocket regression for both
  ordered and queued-at-close sequences.
- [x] 2.2 Verify the old code fails with `response_create_gate_timeout` and the
  candidate passes with both responses completed in order.
