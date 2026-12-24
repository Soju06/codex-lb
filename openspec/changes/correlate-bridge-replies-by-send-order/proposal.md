# Change: correlate-bridge-replies-by-send-order

## Why

`response.created` carries no request id. The HTTP bridge gives it to the oldest pending request that has no response id yet. When a request leaves `pending_requests` after its `response.create` was sent but before upstream named the response (an `error` frame without a response id, a stale removal, an abandoned retry), its late reply goes to the next request on that socket. Every later reply then slips by one: each client receives a complete, well-formed answer to somebody else's request.

Seen on 1.24.0: two `invalid_response` errors on one bridge session were followed by about six minutes in which each answer on that session went to the request after its owner, 236 of 644 requests in that run. `main` still assigns replies the same way.

## What Changes

- Each upstream socket of an HTTP bridge session keeps a small reply ledger: the one request sent whose response is not named yet, the response being produced, and the response ids already created there. A reconnect starts a new ledger.
- The single send helper refuses a `response.create` while another request on that socket is still unnamed, or when the socket is fenced. The submitter gets the existing pre-dispatch 502 "HTTP responses session bridge is closed".
- `response.created` goes only to the request recorded as sent. If that request is gone, the reader fails and closes the socket.
- Output without a response id goes to the response created last on that socket, or before any `response.created` to the request just sent. This relies on upstream running the creates on one socket in turn.
- A terminal event whose response id was already created on the socket no longer falls back to a request that is still waiting for its own.
- An error that identifies the refused request by its input (`previous_response_not_found`, missing tool output, or an `invalid_request_error` before `response.created` with a code other than `invalid_response`) is final and keeps the socket usable. A request ended by any other event that does not name its response fences the socket: running streams finish, new requests use a new socket.

No new setting and no schema change. The direct WebSocket surface is unchanged.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `responses-api-compat`: ADDED requirements "HTTP bridge replies reach only the request they answer", "HTTP bridge sockets with an unanswered request are not reused" and "HTTP bridge output without a response id follows creation order".

## Impact

- Code: `app/modules/proxy/_service/support.py` (ledger), `http_bridge/request_submit.py` (send guard), `http_bridge/upstream_events.py` (reply ownership).
- Behaviour: after an error without a response id, requests waiting on that session get a retryable 502 and the next request opens a new socket.
- Operators: no action.
