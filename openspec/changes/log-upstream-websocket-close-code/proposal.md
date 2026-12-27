## Why

When the upstream WebSocket behind a streamed HTTP Responses request closes
before a terminal event, the close code is dropped. The request fails as
`stream_incomplete` and nothing says how the socket ended. Refs #2471.

## What Changes

- Log one warning with the request id and the close code when this happens.
  The close reason is not logged.

## Impact

Logging only. Client-visible events, request logs, retries and account health
are unchanged.
