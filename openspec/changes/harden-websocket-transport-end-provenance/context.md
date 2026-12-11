## Decision

This decision and the table below scope the changed evidence rule to the
direct Python `websockets` receive path and the routed aiohttp `receive()`
path. The native helper's classification, including backpressure, is
unchanged.

`transport_ended` records evidence that the upstream socket is gone. An aiohttp
`ERROR` message returned by `receive()` with no known transport cause needs
independent evidence that the socket is closed; decode and WebSocket protocol
errors are excluded even then. The `aiohttp.WebSocketError` exclusion applies
only to an exception carried by a returned `ERROR` message; an exception raised
directly by `receive()` follows the raised-path row below. `UnicodeError` is excluded on both paths when it is the classified exception.
On the raised aiohttp path a stored heartbeat timeout takes precedence.

| Adapter outcome | `transport_ended` |
| --- | --- |
| Close-kind message (any adapter) | true |
| `ConnectionClosed*` (websockets) | true |
| aiohttp returned `ERROR` with `ConnectionError`, `ServerDisconnectedError`, a classified heartbeat timeout, or a classified process-network failure | true |
| `UnicodeError` (decode failure), returned or raised (raised coverage is the direct adapter's `recv()` raising `UnicodeError`, as mocked) | false |
| aiohttp returned `ERROR` carrying `aiohttp.WebSocketError` | false |
| aiohttp returned `ERROR`, missing or unrecognized exception, socket open | false |
| aiohttp returned `ERROR`, missing or unrecognized exception, socket closed | true |
| Exception raised directly by aiohttp `receive()` | `ConnectionError`, `ServerDisconnectedError`, or closed socket → true; decode errors → false; other exceptions on an open socket → false |

A `false` for a returned `ERROR` with a missing or unrecognized exception on
an open socket does not change health or settlement policy; it only lets that
message take the relay's existing non-transport drop treatment when that
treatment's existing gates apply. There is no blanket health or neutral
outcome.

## Native helper WebSocket protocol (as implemented)

Source: `crates/codex-lb-protocol/src/lib.rs`, `crates/codex-lb-egress/src/websocket.rs`,
`app/core/clients/native_egress.py`. Python requires the
`websocket_close_frame_provenance_v1` capability in the handshake.

Helper events, one JSON object per line, each with `request_id`:

- `websocket_open`: the required first event after a successful
  `websocket_connect`. It carries the handshake `status` (integer HTTP status)
  and `headers` — the actual handshake response headers on the wire as a JSON
  array of two-string `[name, value]` pairs, one pair per header occurrence,
  lowercase names, values decoded lossy UTF-8 from raw bytes. The Rust producer
  emits it only after the tungstenite client handshake completes, which accepts
  only `101 Switching Protocols`; a non-101 response or any other handshake
  failure is delivered instead as an initial `websocket_error` with
  `failure_phase` `connect` — an HTTP denial carries `status`, `headers`, and
  base64 `body`, a connect timeout is retryable. The Python consumer handles an initial
  `websocket_error` before checking for `websocket_open`. A connect failure
  raises `NativeEgressTransportError`. On success, the consumer checks the
  shape of the open event's `status` and `headers`. Its Python `int` check
  permits decoded JSON booleans. The producer guarantees status 101.
  An unexpected first event or malformed open event raises a protocol error.
- `websocket_text` / `websocket_responses_text`: text frame (the second adds
  interpreted `event_type`, `payload`, `payload_response_id`, `sequence_number`).
- `websocket_binary`: `data` is standard base64; invalid base64 is a protocol error.
- `websocket_sent`: acknowledges a command by `command_id`.
- `websocket_close`: `code` and `reason` (both nullable) and a required boolean
  `close_frame_received`. It is `true` only for a Close frame read from the peer.
  It is `false` when the stream ended with no Close frame and when the helper sent
  the Close itself. A missing or non-boolean value is a protocol error.
- `websocket_error`: `message`, `failure_phase`, `retryable_same_contract`,
  `is_tls_verification_failure`, optional `status`, `headers`, `body`. It may
  arrive as the first event when the handshake fails (`failure_phase`
  `connect`).
- `cancelled`.

`websocket_close` is terminal. Python ends its session event reader on
`websocket_error`, but a command-scoped helper error (`command_id`, emitted
when a send or close command fails) is not proof that the upstream socket
closed. Failure phase `transport`
is a peer reset without a close handshake (tungstenite
`ResetWithoutClosingHandshake`) or an I/O error. The `protocol` phase also
covers local message-size limits as well as frame and UTF-8 errors. Python maps `protocol` to
`NativeEgressProtocolError` (not a transport end) and other phases to
`NativeEgressTransportError`. Only phases in the relay allowlist reach request
logs; unknown phases are dropped.

## Example

The direct websockets adapter's `recv()` raises `UnicodeDecodeError` after the
state turns `CLOSED` (the regression mocks that raise). The adapter returns an
error message with `transport_ended=False`, so the bridge does not treat it as a
frame-less drop. This records the covered decode exception path only; it is not
a claim about how the real `websockets` dependency or wire data reports decode
faults.
