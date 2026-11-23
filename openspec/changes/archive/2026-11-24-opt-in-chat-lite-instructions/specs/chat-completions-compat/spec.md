## ADDED Requirements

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
- **AND** once a Lite send is attempted, the gateway MUST NOT re-encode or automatically replay it through bridge recovery

#### Scenario: Tool scheduling has not been opted into explicitly
- **WHEN** `parallel_tool_calls` is true, or function tools are present, the field is omitted and the header does not opt into serial tools
- **THEN** the gateway MUST keep the standard representation

#### Scenario: Caller opts into serial tools only on Lite
- **WHEN** an otherwise compatible Chat request uses `preserve-serial` and omits `parallel_tool_calls`
- **THEN** the gateway MUST set `parallel_tool_calls: false` only on the Lite representation
- **AND** the gateway MUST leave the standard representation unchanged if conversion does not apply
