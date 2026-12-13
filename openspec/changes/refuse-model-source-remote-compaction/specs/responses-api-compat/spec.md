# responses-api-compat Delta

## MODIFIED Requirements

### Requirement: OpenAI-compatible sources route only compatible public routes

OpenAI-compatible sources SHALL serve only supported route shapes:
`/v1/chat/completions`, `/v1/responses`, `/backend-api/codex/responses`,
or `/v1/audio/transcriptions`. Native compaction, file upload, control-plane
and WebSocket bridge routes MUST remain subscription-backed unless an explicit
requirement defines source behavior. For compaction, apply the refusal rule
below.

#### Scenario: Chat completions routes to OpenAI-compatible source

- **GIVEN** an enabled OpenAI-compatible source declares chat-completions support
- **AND** the authenticated API key is allowed to use that source/model
- **WHEN** the client calls `POST /v1/chat/completions` with that model
- **THEN** the proxy forwards the request to the source's configured base URL
  using the source's upstream API key

#### Scenario: Codex-native Responses route uses Responses-compatible source

- **GIVEN** an enabled OpenAI-compatible source declares Responses support
- **AND** it exposes model `deepseek-v4-flash`
- **WHEN** a client calls `POST /backend-api/codex/responses` with model `deepseek-v4-flash`
- **THEN** the proxy forwards the request to that source's Responses endpoint

#### Scenario: Chat-only source is not used for Codex-native Responses route

- **GIVEN** an enabled OpenAI-compatible source exposes model `local-coder`
- **AND** the source declares Chat Completions support only
- **WHEN** a client calls `POST /backend-api/codex/responses` with model `local-coder`
- **THEN** the request is not routed to that source
- **AND** subscription-backed Codex routing rules continue to apply

#### Scenario: Compaction request is not source-routed

- **GIVEN** an enabled Responses-compatible source exposes model `deepseek-v4-flash`
- **AND** a client calls `POST /backend-api/codex/responses` for that model whose
  input ends with a terminal `compaction_trigger` item
- **THEN** the request is not forwarded to the external source
- **AND** the response is HTTP 400 with error type `invalid_request_error` and
  code `compaction_unsupported`
- **AND** no subscription account is selected for the request

#### Scenario: V1 compaction_trigger remains eligible for model sources

- **GIVEN** an enabled Responses-compatible source exposes model `deepseek-v4-flash`
- **AND** a client calls `POST /v1/responses` for that model whose input ends with
  a terminal `compaction_trigger` item
- **THEN** the request remains eligible for that Responses-compatible source
- **AND** it is not forced onto subscription account selection by the Codex-only
  compaction source-route exclusion

#### Scenario: File-referencing request is not source-routed

- **GIVEN** an enabled Responses-compatible source exposes model `deepseek-v4-flash`
- **AND** a client calls `/backend-api/codex/responses` or `/v1/responses` for that
  model whose input references an uploaded `input_file`/`input_image` `file_id`
- **THEN** the request is not forwarded to the external source
- **AND** it follows the subscription path so the account-scoped file pin is honored

#### Scenario: Audio transcription routes to OpenAI-compatible source

- **GIVEN** an enabled OpenAI-compatible source declares audio transcriptions support
- **AND** it exposes model `whisper-large-v3`
- **WHEN** the client calls `POST /v1/audio/transcriptions` with multipart
  field `model=whisper-large-v3`
- **THEN** the proxy forwards the multipart request to the source's
  `/audio/transcriptions` endpoint
- **AND** the request uses the source's upstream API key

#### Scenario: Non-source transcription model keeps subscription validation

- **GIVEN** no audio-transcriptions-compatible source exposes model `gpt-4o-mini`
- **WHEN** the client calls `POST /v1/audio/transcriptions` with
  `model=gpt-4o-mini`
- **THEN** the proxy returns the existing unsupported transcription model error

## ADDED Requirements

### Requirement: Model-source models refuse remote compaction

The proxy MUST return HTTP 400 `invalid_request_error` /
`compaction_unsupported` for an enabled Responses source model on a standalone
compact POST or a native Responses POST with a terminal `compaction_trigger`.
The refusal MUST occur before subscription selection, admission or usage
reservation, with no dispatch log entry.

#### Scenario: Standalone compact request for a source model is refused

- **GIVEN** an enabled Responses-compatible source exposes model `deepseek-v4-flash`
- **WHEN** a client calls `POST /backend-api/codex/responses/compact` or
  `POST /v1/responses/compact` with model `deepseek-v4-flash`
- **THEN** the response is HTTP 400 with error type `invalid_request_error` and
  code `compaction_unsupported`
- **AND** the source upstream receives no request
- **AND** no subscription account is selected and no usage reservation is held

#### Scenario: Source model without a trigger still routes to the source

- **GIVEN** an enabled Responses-compatible source exposes model `deepseek-v4-flash`
- **WHEN** a client calls `POST /backend-api/codex/responses` for that model
  without a `compaction_trigger` item
- **THEN** the proxy forwards the request to that source's Responses endpoint

### Requirement: Compaction refusal uses ordinary source selection

The proxy MUST try the raw alias before the normalized model and honor the API
key model allowlist, source assignment scope and subscription-registry precedence.
For a model served only by a disabled source or source model, the proxy MUST
return the existing HTTP 503 `model_source_disabled` at the same boundary.

#### Scenario: Compaction for a disabled-source model is refused as disabled

- **GIVEN** a Responses-compatible source exposes model `deepseek-v4-flash`
- **AND** the source is disabled
- **WHEN** a client calls `POST /backend-api/codex/responses` for that model
  with a terminal `compaction_trigger` item, or `POST /backend-api/codex/responses/compact`
  or `POST /v1/responses/compact` with that model
- **THEN** the response is HTTP 503 with code `model_source_disabled`
- **AND** no subscription account is selected and no usage reservation is held

#### Scenario: Subscription model keeps the compact flow

- **GIVEN** model `gpt-5.6-sol` is in the subscription model registry
- **AND** an enabled Responses-compatible source also lists `gpt-5.6-sol`
- **WHEN** an unscoped client calls `POST /backend-api/codex/responses` for that
  model with a terminal `compaction_trigger` item
- **THEN** the request reaches subscription account selection for the compact flow
- **AND** it is not refused with `compaction_unsupported`

### Requirement: Subscription owner takes precedence over compaction refusal

A terminal-trigger request whose `previous_response_id` has a recorded
subscription owner MUST keep the subscription compact flow, including when the
API key's source scope lists the same model.

#### Scenario: Subscription continuity takes precedence over compaction refusal

- **GIVEN** a Responses-compatible source exposes the requested model
- **AND** `previous_response_id` has a recorded subscription account owner
- **WHEN** a client calls `POST /backend-api/codex/responses` with that anchor
  and a terminal `compaction_trigger`
- **THEN** the request keeps the subscription compact flow
- **AND** it is not refused with `compaction_unsupported` or dispatched to the source
