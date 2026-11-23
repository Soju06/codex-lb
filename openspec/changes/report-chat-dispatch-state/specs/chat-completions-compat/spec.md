## ADDED Requirements

### Requirement: Report local Chat bridge dispatch state on opt-in

The streaming Chat endpoint MUST retain the ordinary error format. For local bridge transport failures on a request with `X-Codex-LB-Dispatch-Recovery: 1`, it MUST report known dispatch evidence in `error.codex_lb_dispatch`. The extension carries version `1`, a state of `not_dispatched`, `unconfirmed`, or `accepted`, and a boolean `retryable`.

#### Scenario: Local transient failure with no dispatch
- **WHEN** a local transient failure terminates a covered request before any upstream send attempt, and no alternate dispatch can occur
- **THEN** the gateway MUST report `not_dispatched` with `retryable: true` in the HTTP JSON or terminal SSE error

#### Scenario: Send attempted without a matching acknowledgement
- **WHEN** a send is attempted but a matching acknowledgement has not been observed
- **THEN** the gateway MUST report `unconfirmed` with `retryable: false`, including after a send exception, deadline, or peer close

#### Scenario: Acknowledgement or output precedes a failure
- **WHEN** matching acknowledgement or output precedes the transport failure
- **THEN** the gateway MUST report `accepted` with `retryable: false`
- **AND** it MUST preserve previously emitted output and emit exactly one terminal error

#### Scenario: Evidence is absent or not owned by the gateway
- **WHEN** the caller has not opted in, evidence is unavailable, or the error is not gateway-owned
- **THEN** the gateway MUST NOT authorize retry or pass through an upstream-provided value in the reserved namespace
- **AND** application errors MUST NOT become retryable transport failures

### Requirement: Limit client recovery to established non-dispatch

An opted-in client MUST authorize no more than one automatic retry per model step and only with a recognized extension containing `not_dispatched` and `retryable: true`. Client-observed output MUST take precedence over such authorization. Positive evidence MUST come from the configured, non-redirected Chat request, in an error of type `server_error` delivered by HTTP 5xx JSON or as an SSE terminal.

#### Scenario: Retry budget is exhausted
- **WHEN** the client receives a second eligible failure for the same model step
- **THEN** it MUST stop and report the failure

#### Scenario: The failed request cannot be replayed safely
- **WHEN** the error is missing valid non-dispatch evidence, the client received output, or the caller cancelled
- **THEN** the client MUST NOT automatically re-dispatch the request
- **AND** it MUST retain previously received output as an incomplete attempt without executing incomplete tool calls
