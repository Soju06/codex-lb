## ADDED Requirements

### Requirement: Streaming Chat clients may configure the existing local pre-dispatch budget

For local subscription streaming Chat Completions, the gateway SHALL recognize one `X-Codex-LB-Pre-Dispatch-Retry` field and use it instead of the default reconnect schedule. A missing field preserves the current behavior.

#### Scenario: Valid local request uses exactly one reconnect budget
- **WHEN** a streaming Chat or Chat Lite request (including the slash alias) over the local bridge supplies `v=1; retries=N; initial-backoff-ms=M` with decimal integers `0<=N<=5` and `0<=M<=10000`
- **THEN** it SHALL use N retries in place of the current schedule, with delays of M milliseconds doubled for each subsequent retry and capped at 10000 ms per delay
- **AND** zero retries SHALL allow no configured reconnect
- **AND** all attempts SHALL use the original downstream request, deadline, and reservation

#### Scenario: Invalid or conflicting opt-in is rejected
- **WHEN** the ingress transport policy selects the bridge for a streaming Chat request and it has duplicate fields, unknown version or field, missing/invalid parameters, or also supplies the legacy dispatch-recovery header
- **THEN** the gateway SHALL return HTTP 400 before capacity denial, reservations, media/frame routing gates, or upstream dispatch
- **AND** the legacy header alone SHALL retain its existing contract

#### Scenario: Outside the local bridge path
- **WHEN** a request uses an external model source, raw HTTP, remote owner, or a route other than streaming Chat Completions
- **THEN** the preference SHALL NOT grant configurable retries on that path
- **AND** on a request admitted to the local bridge with the opt-in, a failed upgrade SHALL NOT open a raw HTTP fallback or a second transport retry loop

### Requirement: Configurable Chat reconnect requires local proof of no dispatch and no output

The gateway SHALL retry only a trusted transient local WebSocket dial failure or a locally fenced expiry before send. It SHALL prove zero send attempts, exclusive local ownership, and no downstream output. It SHALL NOT infer dispatch state from upstream errors.

#### Scenario: Transient handshake fails before a model frame is written
- **WHEN** the trusted local connector times out during an upgrade and no model send was attempted
- **THEN** the current consumer may reconnect within the configured budget
- **AND** any successful model response SHALL be returned on the original HTTP/SSE stream

#### Scenario: Request is not provably unsent
- **WHEN** any send was attempted, upstream accepts or emits output, any SSE body output has started, or an upstream error merely claims non-dispatch
- **THEN** no configured reconnect SHALL occur
- **AND** a disconnect or cancellation SHALL stop recovery, and a delay that does not fit the original budget SHALL NOT start another attempt

#### Scenario: Quota rejection and ownership
- **WHEN** a quota terminal or a continuity ownership constraint is encountered
- **THEN** the new budget SHALL NOT retry the quota rejection or override ownership
- **AND** the existing explicit quota account-walk contract SHALL remain separate
