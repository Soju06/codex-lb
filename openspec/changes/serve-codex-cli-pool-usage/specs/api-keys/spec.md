## ADDED Requirements

### Requirement: `/backend-api/wham/usage` serves the pool's Codex rate limits

`GET /backend-api/wham/usage` and `/backend-api/wham/usage/` MUST return the pool's `RateLimitStatusPayload` (`plan_type` via `_plan_type_for_accounts`, `rate_limit` with `primary_window`/`secondary_window`/`monthly_window` using `18000`/`604800`/`2592000` seconds, `credits`, `rate_limit_reset_credits`, `additional_rate_limits`) from a read-only aggregate without refreshing or mutating account health.

#### Scenario: Codex CLI reads the pool through a personal login

- **WHEN** a client calls `GET /backend-api/wham/usage` with a valid ChatGPT
  bearer whose `chatgpt-account-id` is not in the pool
- **AND** one cheap upstream usage validation succeeds
- **THEN** the response is 200 with the pool's windows and the pool's
  `plan_type`
- **AND** the payload contains none of the caller's personal window values

#### Scenario: A repeated poll reuses the proof

- **WHEN** the same ChatGPT bearer and `chatgpt-account-id` call
  `GET /backend-api/wham/usage` twice within 60 seconds
- **AND** the first validation succeeds
- **THEN** the second read is answered 200 without another upstream call

#### Scenario: A refused bearer is revalidated on the next attempt

- **WHEN** the upstream rejects a bearer with 401 or 403
- **THEN** the system returns 401 and does not cache the failure
- **AND** the next call with that bearer issues another upstream validation

#### Scenario: Validation is not retried

- **WHEN** the upstream answers a foreign-bearer validation with 429 or a
  retryable failure status
- **THEN** the system returns 429 (or 502 for a non-429 failure) after a
  single upstream request

#### Scenario: Missing or invalid bearer

- **WHEN** a client calls `GET /backend-api/wham/usage` without a bearer
- **THEN** the system returns 401 in the OpenAI error format
- **WHEN** the upstream rejects the bearer with 401 or 403
- **THEN** the system returns 401
- **WHEN** the upstream rejects the bearer with 429
- **THEN** the system returns 429

#### Scenario: Balancer API key keeps the API-key view

- **WHEN** a client calls `GET /backend-api/wham/usage` with a valid
  `sk-clb-...` key
- **THEN** the route authenticates it as an API key
- **AND** the payload matches the `/api/codex/usage` API-key payload
- **AND** `hide_upstream_quota_from_api_keys` gates the pool windows exactly
  as it does on `/api/codex/usage`

#### Scenario: Empty pool still answers with a valid plan

- **WHEN** no pool account is selectable
- **THEN** `GET /backend-api/wham/usage` returns 200 with `plan_type` from the
  pool fallback (`guest`) and no windows

### Requirement: `/backend-api/wham/usage` validates callers without retries and maps failures

The route MUST NOT use the router-level API-key guard; its dependency SHALL accept `sk-clb-...` balancer keys (keeping the `/api/codex/usage` view) or a ChatGPT OAuth bearer proved once against upstream (`60` s / `1024`-entry hashed cache, singleflight, no retries, failures uncached). Missing/401/403 MUST return `401`, `429` MUST return `429`, and other validation failures MUST return `502`.

#### Scenario: Missing or invalid bearer returns expected error status

- **WHEN** a client calls `GET /backend-api/wham/usage` without a bearer or with an upstream 401/403
- **THEN** the system returns `401`
- **WHEN** upstream validation returns `429` or `5xx`/timeout
- **THEN** the system returns `429` or `502` respectively without retrying

### Requirement: `/api/codex/usage` API-key payloads are Codex-readable

The API-key branch of `GET /api/codex/usage` MUST return `_plan_type_for_accounts` (or `guest`), never `api_key`. When the key has no credit limits, `usage_sections` includes `upstream_limits`, and `hide_upstream_quota_from_api_keys` is false, it SHALL populate `rate_limit` from `_build_aggregate_credit_limits` (`5h`/`daily` → `18000`/`86400`, `7d`/`weekly` → `604800`, `monthly` → `2592000`).

#### Scenario: Key without limits gets pool windows

- **WHEN** a valid API key with no credit limits calls
  `GET /api/codex/usage`
- **AND** the pool reports 5h and 7d aggregate credit windows
- **THEN** `rate_limit.primary_window` and `rate_limit.secondary_window` are
  populated from those windows
- **AND** `plan_type` is the pool plan type and not `api_key`

#### Scenario: Key with limits keeps its own windows

- **WHEN** a valid API key with 5h and 7d credit limits calls
  `GET /api/codex/usage`
- **THEN** the windows come from the key's own limits
- **AND** `plan_type` is still the pool plan type

#### Scenario: Privacy toggle suppresses the pool fallback

- **GIVEN** `hide_upstream_quota_from_api_keys` is `true`
- **WHEN** a valid API key with no credit limits calls
  `GET /api/codex/usage`
- **THEN** the response does not expose the pool's aggregate windows

### Requirement: Unrecognised `/backend-api/*` reads are relayed upstream

`GET /backend-api/*` paths without a dedicated handler (excluding `/backend-api/codex/*` and `/backend-api/wham/usage*`) SHALL relay to `upstream_base_url` via one client module using a cookie-free session (`DummyCookieJar`), refusing `sk-clb-` keys, stripping cookies/hop-by-hop/`Connection`-nominated headers, forwarding only caller auth/metadata, and refusing redirects.

#### Scenario: Workspace routing discovery stays available

- **WHEN** the CLI requests `GET /backend-api/wham/accounts/check` while
  `chatgpt_base_url` names this balancer
- **THEN** the request is relayed upstream with the caller's bearer and
  `chatgpt-account-id`
- **AND** the caller receives the upstream payload, not a 404

#### Scenario: Pool-owned paths are not relayed

- **WHEN** a request targets `/backend-api/wham/usage` or any
  `/backend-api/codex/*` path
- **THEN** the dedicated route handles it and the relay is not reached

#### Scenario: A method-mismatched pool path is not relayed

- **WHEN** a `GET` targets `/backend-api/codex/responses` (a POST-only route)
  or `/backend-api/codex/models/`
- **THEN** the relay does not answer it and no upstream request is made

## MODIFIED Requirements

### Requirement: API Key Bearer authentication guard

The system MUST validate Bearer API keys via sha256 lookup as a router `Security` dependency returning typed `ApiKeyData` (never `request.state`) on `/v1/*`, `/backend-api/codex/*`, and `/backend-api/transcribe` when `api_key_auth_enabled` is true, excluding `/api/codex/usage` and `/backend-api/wham/usage`. Failures MUST raise an OpenAI-envelope domain exception.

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
- **THEN** the dependency returns `None` and the request proceeds without authentication

#### Scenario: API key auth disabled rejects non-local requests

- **WHEN** `api_key_auth_enabled` is false
- **AND** the request is classified as non-local
- **AND** the request socket peer IP is outside configured `proxy_unauthenticated_client_cidrs`
- **THEN** the dependency rejects the request with 401

#### Scenario: Wham usage excluded from API key guard scope

- **WHEN** `api_key_auth_enabled` is true and a request is made to `/backend-api/wham/usage`
- **THEN** the router-level API key guard is not applied
- **AND** the dedicated usage-identity dependency authenticates the request
