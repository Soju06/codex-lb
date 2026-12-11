## 1. Specification

- [x] 1.1 Scope positive transport-end evidence and `UnicodeError` exclusion to direct Python `websockets` and routed aiohttp receive paths.
- [x] 1.2 Document the native helper WebSocket protocol as implemented, without imposing the receive-path rule on native helper/backpressure.

## 2. Implementation

- [x] 2.1 Exclude `UnicodeError` from `transport_ended` in the direct `recv` path and the aiohttp raised and returned paths.
- [x] 2.2 Require a closed socket for a non-protocol aiohttp `ERROR` without a known transport cause.

## 3. Regression Coverage

- [x] 3.1 Direct `recv` raising a simulated `UnicodeError` on a closed socket and aiohttp decode errors (returned, raised) are not transport ends; the exceptions are simulated, not observed wire behavior.
- [x] 3.2 Unknown-origin `ERROR` ends the transport only on a closed socket.
- [x] 3.3 Known transport exceptions still end the transport.
