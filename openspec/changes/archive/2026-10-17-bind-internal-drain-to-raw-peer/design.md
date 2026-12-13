## Context

Internal drain routes use a loopback-only transport contract. The outer
middleware preserves the socket peer before projecting forwarded client
metadata, but these three routes previously inspected the projected address.

## Decisions

Use one shared guard before deadline parsing, state mutation or bridge calls.
Reuse the loopback classifier for both the raw peer and the resolved client.
Missing either address denies access.

Preserve the standard health routes, response schemas, drain deadline handling
and local preStop calls. A local reverse proxy still needs a local resolved client.

## Verification

Exercise all three routes through the real app middleware with IPv4 and IPv6
peers and forwarded client addresses. Assert denied requests do not mutate state
or invoke bridge callbacks. Exercise legitimate local start/status/stop and
existing preStop/deadline tests. Compare the new cases with unmodified main.
