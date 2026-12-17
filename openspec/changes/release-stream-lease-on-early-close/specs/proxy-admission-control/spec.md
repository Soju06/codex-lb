## ADDED Requirements

### Requirement: Native give-up closes the upstream stream and releases its account lease

When the native Responses path gives up on an upstream transport failure, the proxy MUST close the upstream stream generator that holds the account stream lease before it raises the `stream_incomplete` error. Each lease-holding wrapper between the consumer and the upstream stream MUST close its inner stream when it is closed or raises, so the upstream generator's cleanup runs and the account stream lease is released.

#### Scenario: Native transport give-up releases the stream lease

- **GIVEN** a native Responses stream whose upstream emitted at least one event and then a synthetic transport failure
- **WHEN** the proxy gives up and raises `stream_incomplete`
- **THEN** the upstream stream generator's cleanup runs
- **AND** the account stream lease is released

### Requirement: Early Responses body close releases the probed stream lease

When the ASGI response exits during startup handoff, including after a failed header or body write, the proxy MUST cancel and join pending source pulls before closing the probed source, even if the body iterator or normalizer has not started.

#### Scenario: Responses disconnect during startup handoff releases the stream lease

- **GIVEN** the startup probe has begun pulling the lease-holding Responses source
- **WHEN** the ASGI writer disconnects before consuming the probed event
- **THEN** the proxy cancels and joins any pending startup pull before closing the source
- **AND** the account stream lease is released even if the normalizer has not started
