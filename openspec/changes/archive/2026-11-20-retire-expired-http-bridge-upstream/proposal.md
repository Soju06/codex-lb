## Why

A pooled HTTP bridge can receive an upstream websocket lifetime terminal, remain eligible for reuse, and send the next turn to the expired socket. An image turn then correctly refuses ambiguous replay, but fails unnecessarily on an already expired connection.

## What Changes

- Fence the affected HTTP bridge generation as soon as the reader recognizes the exact upstream `websocket_connection_limit_reached` terminal code, even when no request matches it.
- Preserve the matched terminal and use existing settlement and retirement for its peers and resources. An eligible later request can open a fresh generation through normal ownership and admission checks.
- Do not add timer-based rotation, change generic close handling, or relax image replay safeguards.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `responses-api-compat`: Define the HTTP bridge generation transition on an upstream connection lifetime terminal.

## Impact

HTTP-to-upstream-WebSocket bridge reader, dispatch and lifecycle; no public API, configuration, or schema changes.
