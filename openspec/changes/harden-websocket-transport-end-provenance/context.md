## Decision

`transport_ended` records evidence that the upstream socket is gone. An aiohttp
`ERROR` with no known transport cause needs independent evidence that the socket
is closed; decode and WebSocket protocol errors are excluded even then.

| Adapter outcome | `transport_ended` |
| --- | --- |
| Close-kind message (any adapter) | true |
| `ConnectionClosed*` (websockets) | true |
| aiohttp `ERROR` with `ConnectionError`, `ServerDisconnectedError`, a classified heartbeat timeout, or a classified process-network failure | true |
| `UnicodeError` (decode failure) | false |
| aiohttp `WebSocketError` | false |
| aiohttp `ERROR`, missing or unrecognized exception, socket open | false |
| aiohttp `ERROR`, missing or unrecognized exception, socket closed | true |

## Native helper WebSocket protocol (as implemented)

Source: `crates/codex-lb-protocol/src/lib.rs`, `crates/codex-lb-egress/src/websocket.rs`,
`app/core/clients/native_egress.py`. Python requires the
`websocket_close_frame_provenance_v1` capability in the handshake.

Helper events, one JSON object per line, each with `request_id`:

- `websocket_text` / `websocket_responses_text`: text frame (the second adds
  interpreted `event_type`, `payload`, `payload_response_id`, `sequence_number`).
- `websocket_binary`: `data` is standard base64; invalid base64 is a protocol error.
- `websocket_sent`: acknowledges a command by `command_id`.
- `websocket_close`: `code` and `reason` (both nullable) and a required boolean
  `close_frame_received`. It is `true` only for a Close frame read from the peer.
  It is `false` when the stream ended with no Close frame and when the helper sent
  the Close itself. A missing or non-boolean value is a protocol error.
- `websocket_error`: `message`, `failure_phase`, `retryable_same_contract`,
  `is_tls_verification_failure`, optional `status`, `headers`, `body`.
- `cancelled`.

`websocket_close` and `websocket_error` are terminal. Failure phase `transport`
is a peer reset without a close handshake (tungstenite
`ResetWithoutClosingHandshake`) or an I/O error; `protocol` is any other frame
violation, including invalid UTF-8. Python maps `protocol` to
`NativeEgressProtocolError` (not a transport end) and other phases to
`NativeEgressTransportError`. Only phases in the relay allowlist reach request
logs; unknown phases are dropped.

## Example

A websockets connection raises `UnicodeDecodeError` after the state turns
`CLOSED`. The adapter returns an error message with `transport_ended=False`, so
the bridge does not treat it as a frame-less drop.
