## MODIFIED Requirements

### Requirement: Codex-base Images API aliases

The system SHALL expose `POST /backend-api/codex/images/generations` and
`POST /backend-api/codex/images/edits` as Codex-base equivalents of the
existing `/v1/images/generations` and `/v1/images/edits` handlers. Non-streaming `gpt-image-2` requests MUST use the matching native Codex Images POST endpoint, without a Responses host or a second dispatch through Responses. Streaming and legacy models SHALL retain the Responses adapter. The edit
route MUST accept Codex's JSON `images` array, whose entries contain base64
`image_url` data URLs, and decode those entries before it delegates to the
existing edit pipeline. The aliases MUST apply the same authentication,
validation, account-routing, observability, response-shape, and error-envelope
behavior as their `/v1` counterparts. The aliases MUST NOT be included in the
OpenAPI schema because `/v1/images/*` remains the canonical OpenAI-compatible
surface.

#### Scenario: Native JSON edit or generation

- **WHEN** a scoped key requests a non-streaming GPT Image 2 generation or edit
- **THEN** the selected account sends the validated JSON to the matching Images endpoint, and the proxy records image usage and settles the reservation once
- **AND** an upstream failure releases the reservation without replay through Responses

#### Scenario: Native image diagnostics and accounting

- **WHEN** a native image request succeeds or returns an upstream HTTP error
- **THEN** the proxy SHALL forward a safe `x-codex-imagegen-request-id` when supplied, without replacing the proxy request ID or forwarding unrelated upstream headers
- **AND** the request log SHALL use the effective image model selected after key enforcement

#### Scenario: Codex-base image generation uses the existing handler

- **WHEN** a Codex client sends `POST /backend-api/codex/images/generations`
  with an invalid image model
- **THEN** the service returns the same 400 OpenAI `invalid_request_error` with
  `param: model` as `POST /v1/images/generations`

#### Scenario: Codex-base image editing uses the existing handler

- **WHEN** a Codex client sends JSON `POST /backend-api/codex/images/edits`
  without a non-empty `images[].image_url` data URL
- **THEN** the service returns a 400 OpenAI `invalid_request_error` with
  `param: images`, rather than `405 Method Not Allowed` or a missing-prompt error

#### Scenario: Codex-base alias failures before the handler record route observability

- **WHEN** a request to `POST /backend-api/codex/images/generations` or
  `POST /backend-api/codex/images/edits` fails before the route handler runs
  (for example API-key authentication or request-body validation handled by
  the shared exception layer)
- **THEN** the service records the `images_route_complete` observability entry
  (log and metrics) with the same `generations`/`edits` route label as the
  `/v1` counterpart, exactly once

### Requirement: Internal host selection
Only routes using the Responses adapter MUST select the first visible, unsuppressed host in this order: `gpt-5.6-sol`, `gpt-6-astra`, `gpt-5.5`. For account-scoped API keys, selection MUST consider only candidates compatible with the key's selectable assigned accounts. If none qualifies, they MUST use `gpt-5.6-sol`. The public image model and default account-probe host order MUST remain unchanged.

#### Scenario: Cold registry prefers the current host
- **WHEN** the registry uses the bootstrap catalog
- **THEN** the resolver applies the same Images candidate order and fallback as for a populated registry

#### Scenario: Preferred model unavailable in registry
- **WHEN** only `gpt-5.5` has registry plan visibility without suppression
- **THEN** the internal model is `gpt-5.5`

#### Scenario: Account-scoped API key selects a compatible host
- **GIVEN** `gpt-5.6-sol` is visible only for `pro` accounts and `gpt-5.5` is visible for `plus` accounts
- **WHEN** an API key scoped to a `plus` account sends an Images request
- **THEN** the internal model is `gpt-5.5`

#### Scenario: No candidate qualifies
- **WHEN** no Images candidate has plan visibility without suppression
- **THEN** the selected host is `gpt-5.6-sol` and existing downstream error handling applies