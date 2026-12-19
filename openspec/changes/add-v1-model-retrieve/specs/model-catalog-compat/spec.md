## ADDED Requirements

### Requirement: OpenAI-compatible single-model endpoint retrieves one visible model

`GET /v1/models/{model_id:path}` MUST apply the same `validate_proxy_api_key`
authentication, usage-reservation lifecycle, and catalog visibility rules as
`GET /v1/models`. When `model_id` is visible to the caller, the route MUST
return that exact OpenAI `model` object with status 200 regardless of
`client_version`. Otherwise it MUST return HTTP 404 with
`error.code = "model_not_found"` and `error.type = "invalid_request_error"`.

#### Scenario: Known visible model returns its /v1/models item

- **GIVEN** `gpt-5.2` is visible in the caller's `GET /v1/models` catalog
- **WHEN** a client calls `GET /v1/models/gpt-5.2` (with or without `client_version`)
- **THEN** the response status is 200
- **AND** the response body is the exact OpenAI `model` object emitted for `gpt-5.2` in `GET /v1/models`

#### Scenario: Slash-containing source model slug resolves via path parameter

- **GIVEN** an enabled model source assigned to the caller exposes slug `org/name`
- **WHEN** a client calls `GET /v1/models/org/name`
- **THEN** the response status is 200
- **AND** the response body has `id: "org/name"` and `object: "model"`

#### Scenario: Unknown or hidden model returns OpenAI 404 model_not_found

- **WHEN** a client calls `GET /v1/models/nonexistent-model`
- **THEN** the response status is 404
- **AND** `error.code` is `"model_not_found"`
- **AND** `error.type` is `"invalid_request_error"`

#### Scenario: Allowlist-excluded or unassigned-source model returns 404 model_not_found

- **GIVEN** an API key whose allowlist or source assignment excludes a model present in the global catalog
- **WHEN** the client calls `GET /v1/models/{model_id}` with that API key
- **THEN** the response status is 404
- **AND** `error.code` is `"model_not_found"`
