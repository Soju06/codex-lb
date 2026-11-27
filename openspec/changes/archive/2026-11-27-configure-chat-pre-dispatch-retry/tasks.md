# Configurable streaming Chat pre-dispatch reconnect

- [x] Approve the single v1 wire contract and safety boundaries; confirm typed local timeout and fenced expiry producers in production source.
- [x] Add route acceptance, provenance, no-op/deadline, disconnect and compatibility tests first.
- [x] Thread the opt-in through the local Chat bridge and replace its existing pre-send reconnect schedule for that request only.
- [x] Use a real loopback WebSocket peer to verify legacy not_dispatched and configured same-request recovery; record exact attempt and model-send counts.
- [x] Validate relevant suites and OpenSpec; deliver isolated evidence and report to the coordinating session. No deployment.
