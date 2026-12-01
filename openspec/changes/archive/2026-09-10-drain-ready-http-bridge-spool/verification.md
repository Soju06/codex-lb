# Backlog persistence verification

The production change rearms the existing wake when eligible backlog remains after a bounded pass. The regression tests exercise both spool formats without measuring throughput.

## Regression proof

`tests/unit/test_http_bridge_event_batcher_backlog.py` checks ordered bounded passes, sibling fairness, cancellation during a rearmed write, and sibling progress after persistence failure. Its terminal-ordering test calls `append_terminal_event` and records which batches were persisted when the terminal write began.

Related invariants have dedicated tests:

| Guarantee | Test |
| --- | --- |
| Late chunk writers cannot revive an abandoned operation or grow its spool | `tests/unit/test_bridge_ring_lifecycle.py::test_abandoned_chunk_operation_fences_late_owner_chunk_writers` |
| Concurrent submissions obey the same-session request queue limit | `tests/integration/test_http_responses_bridge.py::test_v1_responses_http_bridge_enforces_queue_limit_atomically_for_same_session` |
