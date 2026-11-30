## 1. Specification

- [x] 1.1 Require positive transport-end evidence; exclude decode errors.
- [x] 1.2 Document the native helper WebSocket protocol as implemented.

## 2. Implementation

- [x] 2.1 Exclude `UnicodeError` from `transport_ended` in all three adapters.
- [x] 2.2 Require a closed socket for a non-protocol aiohttp `ERROR` without a known transport cause.

## 3. Regression Coverage

- [x] 3.1 Decode errors (returned, raised, closed socket) are not transport ends.
- [x] 3.2 Unknown-origin `ERROR` ends the transport only on a closed socket.
- [x] 3.3 Known transport exceptions still end the transport.
