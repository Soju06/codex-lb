## Why

A routed account probe can wait indefinitely after receiving headers if response release or client closure stalls. Native helper backpressure can also block commands before their acknowledgement deadlines begin.

## What Changes

- Bound routed probe response release and client closure independently.
- Bound native helper command dispatch and cancellation without changing replay policy.

## Impact

Force Probe, quota-reset recovery, and native egress command dispatch.
