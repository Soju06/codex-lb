## ADDED Requirements

### Requirement: Explicit compact requests route to Responses model sources

On `/v1/responses/compact` and `/backend-api/codex/responses/compact`, the proxy MUST forward to the selected Responses source's `/responses/compact` if its matched model declares boolean `supports_compaction: true`. Existing API-key scope, model enforcement and registry precedence MUST apply. Native continuity and uploaded-file ownership MUST take precedence. With no native owner, a disabled source MUST produce the existing error without subscription fallback.

#### Scenario: External compact works without subscription accounts
- **GIVEN** an enabled Responses source serves an external model that declares compact support and no subscription accounts exist
- **WHEN** the client posts a compact request for that model on either explicit compact route
- **THEN** the source receives the compact request authenticated with its configured source credential
- **AND** the client receives its compact result without a subscription account lookup failure

#### Scenario: Native continuity remains native
- **GIVEN** a compact request includes a subscription-owned previous response, turn-state alias or uploaded file
- **WHEN** a Responses source also claims the requested model
- **THEN** the source receives no request
- **AND** the existing subscription compact reconciliation determines the result

#### Scenario: A selected source lacks declared compact support
- **WHEN** either explicit compact route selects a Responses source model without a boolean `supports_compaction: true` declaration
- **THEN** the client receives HTTP 400 `invalid_request_error` with code `compaction_unsupported`
- **AND** the proxy performs neither source nor subscription admission and makes no upstream request

#### Scenario: A disabled source does not fall through
- **WHEN** a compact request has no native owner and resolves to a disabled source or source model
- **THEN** the client receives `503 model_source_disabled`
- **AND** neither source nor subscription upstream receives the request

### Requirement: External compact preserves source protocol and dispatch ownership

Source compact MUST preserve history and opaque state. Before admission it MUST apply API-key policy, strip telemetry, resolve wire reasoning effort, apply source overrides, then filter tools by the model's declared capabilities as for regular Responses. Admission MUST use the outgoing payload. Authentication, bounded transport, settlement and cancellation MUST apply. Errors MUST return without fallback. The SDK MUST retain the source envelope and the Codex route MUST normalize output.

#### Scenario: Source compact history is retained
- **WHEN** external compact input contains messages, completed tool pairs and opaque source compaction state
- **THEN** the source receives that history without silent removal
- **AND** source compaction content is returned unchanged within the applicable public envelope

#### Scenario: Hosted tool definitions follow the selected model's capabilities
- **WHEN** the compact payload after source overrides includes supported and unsupported hosted tools
- **THEN** the source receives the supported definitions and function tools
- **AND** the proxy omits unsupported definitions and their dependent choice and include entries as in regular source Responses
- **AND** completed tool history and function call namespaces remain intact

#### Scenario: Limited-key compact usage settles
- **WHEN** a source compact response reports usage for a limited API key
- **THEN** the source dispatch settles the reservation using that usage before reporting success
- **AND** a later request can acquire the released source admission capacity

#### Scenario: Preserved definitions count toward admission
- **WHEN** a compact request's retained tool definitions fill the key's remaining bounded reservation budget
- **THEN** that budget remains reserved until the request settles
- **AND** a concurrent request cannot consume the same remaining quota

#### Scenario: A source declares compact support but lacks the endpoint
- **WHEN** the selected source returns HTTP 404 or 405 for `/responses/compact`
- **THEN** the client receives HTTP 400 `invalid_request_error` with code `compaction_unsupported` and no `Retry-After`
- **AND** the proxy settles the failed attempt and releases its reservation without subscription fallback

#### Scenario: Other source compact errors retain their status
- **WHEN** the selected source returns a rate limit or server error for `/responses/compact`
- **THEN** the client receives the source error with credential redaction and applicable retry metadata
- **AND** no subscription fallback occurs

#### Scenario: Cancellation releases source ownership
- **WHEN** the client disconnects or compact dispatch is cancelled
- **THEN** the source dispatcher releases its connection, admission claim and reservation through its existing cleanup lifecycle
