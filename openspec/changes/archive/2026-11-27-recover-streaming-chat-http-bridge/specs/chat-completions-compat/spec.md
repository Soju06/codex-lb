# chat-completions-compat Delta

## ADDED Requirements

### Requirement: Streaming Chat walks eligible accounts on proven quota rejection

For streaming subscription Chat on the local HTTP bridge, the gateway MUST continue on another eligible account only after a uniquely attributable account quota rejection before upstream acceptance, output or side effects. It MUST use the normal selector, exclude each quota-rejected account for this request, and stop at the original deadline, the runaway ceiling, or loss of exclusion progress.

#### Scenario: Three quota rejections before a fourth account succeeds

- **GIVEN** one portable streaming Chat or Chat Lite request and four eligible accounts
- **WHEN** the first three explicitly reject it for account quota before acceptance and the fourth completes
- **THEN** each quota-rejected account is selected at most once and the original client stream completes
- **AND** every replacement honors API-key scope, effective model eligibility, route policy and account state, and reevaluates Lite eligibility for the final owner

#### Scenario: A rejection is not permission to cross ownership or infer quota from silence

- **WHEN** previous-response, turn-state, conversation, file, durable-operation or routing policy binds the request to an account
- **THEN** recovery does not cross accounts
- **AND** a generic 429, model overload, unknown send, transport silence or absence of downstream output does not establish quota rejection

### Requirement: Streaming Chat reconnects only before the authorized send

The gateway MAY retry local transient WebSocket dial failures or locally fenced expiry before the authorized send. Reconnect MUST use short backoff, an allowance separate from the quota-account walk, the same request deadline, and retain any required account owner. Cancellation MUST stop further attempts.

#### Scenario: Consecutive dial failures precede exactly one send

- **GIVEN** a streaming Chat or Chat Lite request that has not attempted its first send
- **WHEN** successive temporary dials fail and a later connection opens within budget
- **THEN** the request is dispatched once and the same stream completes
- **AND** an immediate successful dial for a quota replacement consumes no connection retry

#### Scenario: Expiry before send differs from an expiry terminal after send

- **WHEN** a retired generation is locally fenced before the authorized send
- **THEN** the gateway may recover within the reconnect budget without changing any required owner
- **BUT WHEN** a send was attempted with unknown outcome, accepted or produced output
- **THEN** expiry alone does not authorize replay

### Requirement: Streaming Chat reports only proven pool quota exhaustion

The canonical pool `usage_limit_reached` error MUST require a nonempty legal candidate domain wholly proven quota-blocked by request-local rejections and/or authoritative active quota evidence. The gateway MUST preserve available authoritative reset information and use the existing Chat JSON or SSE error form.

#### Scenario: Other stops are distinguished from quota exhaustion

- **WHEN** no candidates are eligible, ownership prevents recovery, non-quota restrictions remain, or recovery stops at a deadline, retry ceiling or loss of progress
- **THEN** the gateway reports that cause without claiming quota exhaustion
- **AND** logs distinguish account switches, pre-send reconnects, and stop reasons without request content or credentials

### Requirement: Streaming Chat recovery preserves reservation and dispatch evidence

Recovery MUST use the original logical request and API-key reservation and MUST NOT change dispatch recovery v1 opt-in or evidence semantics. The reservation MUST settle or release once, with deferred account health applied in the existing order.

#### Scenario: Recovery succeeds or stops during cancellation

- **WHEN** the local gateway recovers within the original stream or cancels during recovery
- **THEN** no intermediate failure is exposed on a successful stream, and cancellation does not leak a reservation or lease
- **AND** a dispatched attempt does not become `not_dispatched` because its replacement never sent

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
- **AND** once a Lite send is attempted, the gateway MUST NOT re-encode or automatically replay it through bridge recovery unless the explicit account-quota rule in "Streaming Chat walks eligible accounts on proven quota rejection" authorizes a new attempt.

#### Scenario: Tool scheduling has not been opted into explicitly
- **WHEN** `parallel_tool_calls` is true, or function tools are present, the field is omitted and the header does not opt into serial tools
- **THEN** the gateway MUST keep the standard representation

#### Scenario: Caller opts into serial tools only on Lite
- **WHEN** an otherwise compatible Chat request uses `preserve-serial` and omits `parallel_tool_calls`
- **THEN** the gateway MUST set `parallel_tool_calls: false` only on the Lite representation
- **AND** the gateway MUST leave the standard representation unchanged if conversion does not apply
