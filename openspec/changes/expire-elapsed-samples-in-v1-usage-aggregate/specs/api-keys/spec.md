## MODIFIED Requirements

### Requirement: API keys can read their own `/v1/usage`

`GET /v1/usage` MUST require a valid Bearer API key even when `api_key_auth_enabled` is false, and MUST return only the authenticated key's totals (`request_count`, `total_tokens`, `cached_input_tokens`, `total_cost_usd`), `limits[]`, `upstream_limits[]`, and `account_pool_usage` (respecting `usage_sections`, with OpenAI-envelope validation errors). Elapsed account samples (`reset_at` passed) MUST reset to 0% used with no reset time before `upstream_limits[]` aggregation.

#### Scenario: Missing API key is rejected

- **WHEN** a client calls `GET /v1/usage` without a Bearer token
- **THEN** the system returns 401 in the OpenAI error format

#### Scenario: Invalid API key is rejected

- **WHEN** a client calls `GET /v1/usage` with an unknown, expired, or inactive Bearer key
- **THEN** the system returns 401 in the OpenAI error format

#### Scenario: Key with no usage returns zero totals

- **WHEN** a valid API key with no request-log usage calls `GET /v1/usage`
- **THEN** the system returns `request_count: 0`, `total_tokens: 0`, `cached_input_tokens: 0`, `total_cost_usd: 0.0`

#### Scenario: Usage is scoped to the authenticated key

- **WHEN** multiple API keys have request-log history and one of them calls `GET /v1/usage`
- **THEN** the response includes only the usage totals and limits for that authenticated key

#### Scenario: Upstream limits are separate from API-key limits

- **WHEN** an API key with its own limit calls `GET /v1/usage`
- **AND** upstream Codex aggregate usage data exists
- **THEN** `limits[]` contains the API-key limit values
- **AND** `upstream_limits[]` contains the aggregate Codex credit windows

#### Scenario: Upstream limits are mirrored for legacy clients without API-key limits

- **WHEN** an API key without its own limits calls `GET /v1/usage`
- **AND** upstream Codex aggregate usage data is visible to the key
- **THEN** `upstream_limits[]` contains the aggregate Codex credit windows
- **AND** `limits[]` contains the same aggregate Codex credit windows for legacy client compatibility

#### Scenario: Self-usage works while global proxy auth is disabled

- **WHEN** `api_key_auth_enabled` is false and a client calls `GET /v1/usage` with a valid Bearer key
- **THEN** the system still authenticates that key and returns the self-usage payload

#### Scenario: Elapsed samples do not pin the aggregate reset

- **GIVEN** account A reports a live 5h sample resetting in four hours
- **AND** account B stopped reporting the 5h window and its last sample reset nineteen days ago at 99% used
- **WHEN** an API key with visible upstream limits calls `GET /v1/usage`
- **THEN** the aggregate 5h `reset_at` is account A's reset
- **AND** account B contributes no used credits to the aggregate 5h `current_value`
