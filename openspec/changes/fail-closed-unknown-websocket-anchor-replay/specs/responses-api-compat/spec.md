## MODIFIED Requirements

### Requirement: WebSocket full-resend previous-response misses retry without stale anchor
On a pre-output WebSocket anchor miss, the service MUST retry without the
anchor only when the client restates the full context of this connection's
last completed response. Otherwise it MUST NOT retain or send an anchorless
replay body. A proxy-injected anchor MUST use coverage from the completion
that supplied it.

#### Scenario: full-resend WebSocket follow-up loses just-completed anchor
- **WHEN** a WebSocket `/v1/responses` or `/backend-api/codex/responses` follow-up has `previous_response_id`
- **AND** that anchor is the response this connection last completed
- **AND** the request payload restates that response's stored input prefix, so it carries enough input to be treated as a full resend
- **AND** the completed request was unanchored, safely proxy-anchored, or itself a proven full resend
- **AND** upstream emits `previous_response_not_found` before assigning a response id
- **THEN** the service reconnects the upstream WebSocket
- **AND** it replays the same request without `previous_response_id`
- **AND** the downstream client receives the recovered response events, not the raw `previous_response_not_found` error

#### Scenario: output-only WebSocket tool delta is not replayed as a fresh turn
- **WHEN** a WebSocket `/v1/responses` or `/backend-api/codex/responses` follow-up has `previous_response_id`
- **AND** the request payload carries `function_call_output`, `custom_tool_call_output`, or `apply_patch_call_output` items without their matching tool-call items in the same payload
- **AND** upstream emits `previous_response_not_found` before assigning a response id
- **THEN** the service MUST NOT replay that payload as a fresh turn without `previous_response_id`
- **AND** the downstream client receives a retryable continuity failure rather than a fabricated fresh turn

#### Scenario: delta after an anchor the connection never completed is not replayed as a fresh turn
- **WHEN** a WebSocket `/v1/responses` or `/backend-api/codex/responses` follow-up has `previous_response_id`
- **AND** that anchor is not the response this connection last completed (for example a response that ended `response.incomplete`, an accepted `generate=false` prewarm, or a response from another connection)
- **AND** the request payload is self-contained but carries only the turn's new items, such as a user message
- **THEN** the service MUST NOT retain an anchorless replay body for that request
- **AND** if upstream emits `previous_response_not_found` before assigning a response id, the downstream client receives `previous_response_not_found` rather than a fresh turn built from the new items alone

#### Scenario: restated delta of a client-anchored completion is not replayed as a fresh turn
- **WHEN** a WebSocket `/v1/responses` or `/backend-api/codex/responses` follow-up has `previous_response_id`
- **AND** that anchor is the response this connection last completed, but that response's request was itself anchored by the client and carried only a delta
- **AND** the follow-up input restates that delta and adds new items
- **THEN** the service MUST NOT retain an anchorless replay body for that request
- **AND** if upstream emits `previous_response_not_found` before assigning a response id, the downstream client receives `previous_response_not_found` rather than a fresh turn that omits the earlier context

#### Scenario: Another completion arrives after anchor selection
- **WHEN** the service selects an anchor to inject
- **AND** another completion updates shared continuity state during request preparation
- **THEN** the selected anchor retains the coverage of its own completion
