## MODIFIED Requirements

### Requirement: API Key Bearer authentication guard
The system SHALL validate API keys on protected proxy routes (`/v1/*`, `/backend-api/codex/*`, `/backend-api/transcribe`) when `api_key_auth_enabled` is true. Validation MUST be implemented as a router-level `Security` dependency, not ASGI middleware. The dependency MUST compute `sha256` of the Bearer token and look up the hash in the `api_keys` table.

The dependency SHALL return a typed `ApiKeyData` value directly to the route handler. Route handlers MUST NOT access API key data via `request.state`.

`/api/codex/usage` SHALL NOT be covered by the API key auth guard scope.

The dependency SHALL raise a domain exception on validation failure. The exception handler SHALL format the response using the OpenAI error envelope.

#### Scenario: Disabled auth allowlist uses raw socket peer only
- **WHEN** `api_key_auth_enabled` is false
- **AND** forwarded headers claim a different client IP
- **AND** the request socket peer IP is outside configured `proxy_unauthenticated_client_cidrs`
- **THEN** the dependency rejects the request with 401
- **AND** forwarded headers do not satisfy the explicit allowlist

#### Scenario: API key guard route scope

- **WHEN** `api_key_auth_enabled` is true and a request is made to `/v1/responses`, `/backend-api/codex/responses`, `/v1/audio/transcriptions`, or `/backend-api/transcribe`
- **THEN** the API key guard validation is applied

#### Scenario: Codex usage excluded from API key guard scope

- **WHEN** `api_key_auth_enabled` is true and a request is made to `/api/codex/usage`
- **THEN** API key guard validation is not applied

#### Scenario: Valid API key injected into handler

- **WHEN** `api_key_auth_enabled` is true and a valid Bearer token is provided
- **THEN** the route handler receives a typed `ApiKeyData` parameter (not `request.state`)

#### Scenario: API key auth disabled returns None for local requests

- **WHEN** `api_key_auth_enabled` is false
- **AND** the request is classified as local
- **AND** the client omits a Codex-LB API key
- **THEN** the dependency returns `None` and the request proceeds without authentication

#### Scenario: API key auth disabled rejects non-local requests

- **WHEN** `api_key_auth_enabled` is false
- **AND** the request is classified as non-local
- **AND** the request socket peer IP is outside configured `proxy_unauthenticated_client_cidrs`
- **THEN** the dependency rejects the request with 401

## ADDED Requirements

### Requirement: Optional proxy API keys are enforced per request

When global API key authentication is disabled, protected HTTP and WebSocket routes MUST still authenticate a Bearer credential with the Codex-LB key prefix `sk-clb-` and apply its policies. The existing local or explicitly allowlisted connection requirement MUST still apply. Clients that omit a Codex-LB key MUST keep their existing access. Invalid Codex-LB keys MUST be rejected. A signed internal bridge forward MUST preserve and revalidate an optional Codex-LB key.

#### Scenario: A local client opts into account scope

- **WHEN** global API key authentication is disabled and a local client presents a valid account-scoped Codex-LB key
- **THEN** the proxy authenticates the key and applies its account scope
- **AND** signed bridge forwarding preserves the same scope

#### Scenario: A local client keeps its existing authentication

- **WHEN** global API key authentication is disabled and a local client presents no bearer or a non-Codex-LB bearer
- **THEN** its access and routing remain unchanged

#### Scenario: A supplied proxy key is invalid

- **WHEN** a local client presents a bearer with the Codex-LB key prefix and validation fails
- **THEN** the proxy responds with 401

#### Scenario: A valid optional key does not grant non-local access

- **WHEN** global API key authentication is disabled and a non-local connection outside the allowlist presents a valid Codex-LB key
- **THEN** the proxy rejects the request with 401
