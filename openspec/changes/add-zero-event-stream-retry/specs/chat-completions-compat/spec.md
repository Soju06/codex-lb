## MODIFIED Requirements

### Requirement: Opt-in Chat conversion to Responses Lite

For Chat `messages` requests with `X-Codex-LB-Chat-Instructions: preserve` or `X-Codex-LB-Chat-Instructions: preserve-serial`, the gateway MUST use Responses Lite only on a subscription route whose effective model positively advertises `use_responses_lite` and whose request can be represented without discarding requested behavior. The gateway MUST retain high-priority instructions in the input prefix, never lower them to user messages, and MUST preserve the downstream Chat Completions contract.

#### Scenario: Compatible opted-in subscription request

- **WHEN** a compatible Chat request opts in and its effective subscription model advertises Lite
- **THEN** leading instructions are joined into one developer message immediately after the Lite tool bundle
- **AND** the gateway omits top-level `tools` and puts the mapped function tools in the bundle
- **AND** images, historical tool calls, call identifiers, and tool outputs preserve their data and order

#### Scenario: No positive match

- **WHEN** the request does not opt in, the destination is an external model source, capability is absent or false, or the Chat request cannot be represented without discarding requested behavior
- **THEN** the gateway uses the unchanged route and representation without attempting a Lite request or replaying a rejected Lite request

#### Scenario: The selected subscription account has positive evidence

- **WHEN** a compatible opted-in Chat request uses the direct subscription stream or a local unanchored soft-affinity bridge, and the ordinary routing policy selects an account
- **THEN** the gateway MUST select Lite only if the authoritative snapshot records that exact account and plan advertising the effective model, with unanimous positive Lite support among its advertisers
- **AND** missing evidence for another account MUST NOT change account selection or prevent Lite on the proven serving account
- **AND** missing or conflicting evidence for the selected account MUST preserve the standard representation on the same route without an alternate send

#### Scenario: Continuity-sensitive or additional-quota routing

- **WHEN** the request has a continuity anchor, uses cluster forwarding or an account-bound bridge path, or the model uses additional-quota routing
- **THEN** the gateway MUST retain the standard Chat representation without changing transport, affinity, or account routing

#### Scenario: Final bridge dispatch

- **WHEN** a local unanchored soft-affinity bridge prepares a compatible opted-in Chat request
- **THEN** the gateway MUST check the final socket owner before enqueueing and preserve the standard representation if the Lite frame would exceed the frame limit or the verified full input has changed
- **AND** once a Lite send is attempted, the gateway MUST NOT re-encode or automatically replay it through bridge recovery unless the explicit account-quota rule in "Streaming Chat walks eligible accounts on proven quota rejection" or the opt-in rule in "Streaming Chat retries an opted-in zero-event stream failure once" authorizes a new attempt

#### Scenario: Tool scheduling has not been opted into explicitly

- **WHEN** `parallel_tool_calls` is true, or function tools are present, the field is omitted and the header does not opt into serial tools
- **THEN** the gateway MUST keep the standard representation

#### Scenario: Caller opts into serial tools only on Lite

- **WHEN** an otherwise compatible Chat request uses `preserve-serial` and omits `parallel_tool_calls`
- **THEN** the gateway MUST set `parallel_tool_calls: false` only on the Lite representation
- **AND** the gateway MUST leave the standard representation unchanged if conversion does not apply

## ADDED Requirements

### Requirement: Streaming Chat retries an opted-in zero-event stream failure once

For a streaming subscription Chat request on the local HTTP bridge, the gateway MUST support an opt-in zero-event retry allowance expressed by `X-Codex-LB-Zero-Event-Retry: v=1; retries=N; initial-backoff-ms=M`, where `N` is 0..1 and `M` is 0..10000. The allowance MUST be evaluated by CLB inside the original logical HTTP request. It MUST NOT change dispatch-recovery v1 evidence, authorize host resubmission, or convert an unconfirmed dispatch into a not-dispatched proof.

A physical attempt is eligible only when the terminal failure is `stream_incomplete`, the attempt is `sent_unconfirmed`, a monotonic `application_event_seen` witness is false, no downstream business block was yielded, the request was not cancelled, the original deadline remains live, and budget remains. The failure MUST be exactly one of two typed categories:

- `peer_1011`: `close_origin=peer`, `close_code=1011`, with typed received-before-sent provenance.
- `no_close_frame`: `close_origin=none`, `close_code=null`, with the exact no-close-frame transport evidence.

SSE `: keepalive` comments MUST NOT set the application-event or business-yield witnesses. Any application event, including `response.created`, buffered reasoning, text, tool-call data, or a finish marker, MUST permanently disable retry for that attempt. Generic HTTP 502/503, local watchdog 1011, unknown close provenance, and any downstream business output MUST remain ineligible. Missing or malformed opt-in headers MUST preserve existing behavior.

Typed physical-attempt evidence MUST reach the coordinator before the finalizer publishes `response.failed`/EOF, releases the original reservation, or writes the logical error row. The replacement MUST reuse the actual sending account, final Lite frame when applicable, final cache identity, API-key scope, and original deadline. If any identity cannot be preserved, CLB MUST NOT retry. The failed physical attempt MUST be closed and settled before replacement, and the logical API-key reservation MUST settle exactly once. A successful replacement MUST expose no intermediate failure and MUST produce one final logical request record. If the budget is exhausted or a stop condition applies, CLB MUST return the final terminal error using the existing shape.

#### Scenario: No-close-frame Lite failure is retried and succeeds

- **GIVEN** an opted-in streaming Lite Chat request with one retry
- **WHEN** the first physical attempt is sent, ends with exact no-close-frame `stream_incomplete`, and has no application event or downstream business output
- **THEN** CLB closes and settles that attempt, waits within the original deadline, and starts exactly one replacement with the same account, Lite frame, and cache identity
- **AND** the client receives only the successful replacement stream and one final request record is written

#### Scenario: Peer 1011 zero-event failure is retried

- **GIVEN** an opted-in request whose first physical attempt has typed peer-sent 1011 evidence, no application event, and no downstream business output
- **WHEN** the attempt ends `sent_unconfirmed`
- **THEN** CLB starts exactly one replacement under the same budget and identity constraints

#### Scenario: SSE heartbeat comments do not block retry

- **GIVEN** an opted-in request whose downstream stream contains only SSE `: keepalive` comments before an otherwise eligible failure
- **WHEN** CLB evaluates the attempt
- **THEN** the comments do not count as application events or downstream business output
- **AND** dispatch-recovery v1 `output_started` semantics remain unchanged

#### Scenario: Any application event disables retry

- **GIVEN** an opted-in request whose physical attempt decoded any application event, including buffered reasoning omitted from `response_event_count`
- **WHEN** the attempt ends with an otherwise eligible close shape
- **THEN** CLB does not start a zero-event replacement
- **AND** the existing terminal error is returned

#### Scenario: Any downstream business yield disables retry

- **GIVEN** an opted-in request whose bridge wrapper already yielded a downstream business block
- **WHEN** the physical attempt ends with an otherwise eligible close shape
- **THEN** CLB does not start a zero-event replacement
- **AND** the already yielded content is not replayed or duplicated

#### Scenario: Generic 502, local watchdog, and unknown close remain ineligible

- **WHEN** a streaming Chat attempt ends with generic HTTP 502/503, a locally generated watchdog 1011, or unknown close provenance
- **THEN** the zero-event retry allowance does not apply
- **AND** existing recovery behavior is unchanged

#### Scenario: One replacement only

- **GIVEN** the first-release budget of one zero-event retry
- **WHEN** the replacement also ends with an eligible typed zero-event failure
- **THEN** CLB returns the second terminal error without a third physical attempt

#### Scenario: Cancellation or deadline stops recovery

- **WHEN** the client cancels or the original request deadline expires during backoff or replacement setup
- **THEN** CLB starts no further physical attempt
- **AND** bridge and reservation resources are cleaned up exactly once

#### Scenario: Identity mismatch fails closed

- **WHEN** the actual sending account, final Lite frame, or final cache identity cannot be preserved for the replacement
- **THEN** CLB does not retry
- **AND** the original terminal error is returned
