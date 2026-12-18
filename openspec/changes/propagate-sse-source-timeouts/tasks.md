## Implementation
- [x] Reproduce source TimeoutError as an unbounded heartbeat stream.
- [x] Propagate upstream TimeoutError while preserving genuine idle heartbeats.
- [x] Verify source closure and the ASGI streaming path with bounded regression tests.
- [x] Release the global response-create lease exactly once on cancellation before the first non-comment event.
- [x] Add deterministic route coverage for cancellation during a pending first read and after a forwarded comment.
- [ ] Run the cancellation cases and confirm one explicit release while retaining the lease, followed by a successful request through the one-slot gate.
