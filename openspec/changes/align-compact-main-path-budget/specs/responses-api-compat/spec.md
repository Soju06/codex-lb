## MODIFIED Requirements

### Requirement: Codex compact requests are bounded by the proxy request budget
The service MUST bound the upstream compact call by the remaining compact request budget and preserve the Codex `request_kind` in compact logs. If unset, the compact budget MUST be the smaller of 900 seconds and the effective account lease TTL. Explicit budgets are not clamped. The core client MUST use one total deadline across direct and routed attempts and response reads. The compact SSE idle deadline MUST use the per-request override when set, or `stream_idle_timeout_seconds` otherwise.


#### Scenario: auto-compaction cannot hang past the proxy budget
- **GIVEN** a Codex compact request carries `x-codex-turn-metadata` with `request_kind: "compaction"`
- **WHEN** the service calls upstream
- **THEN** the upstream call receives both connect and total timeout overrides from the remaining compact request budget
- **AND** no total timeout other than `compact_request_budget_seconds` (configured or remaining) is applied to the upstream compact call
- **AND** the request log records `request_kind` as `compaction`

#### Scenario: slow valid compaction receives the default 900-second budget
- **GIVEN** default configuration
- **WHEN** the compact service starts its upstream call
- **THEN** the remaining-budget override pushed to the core client is 870 seconds (900 minus the 30-second settlement reserve)
- **AND** the proxy does not impose the former 150-second upstream window

#### Scenario: an existing shorter lease TTL caps the inherited budget
- **GIVEN** an installation has a 600-second lease TTL from the environment or persisted dashboard settings and no explicit compact budget
- **WHEN** it resolves timeout settings after upgrade
- **THEN** its compact budget is 600 seconds and its lease TTL is unchanged

#### Scenario: Dashboard shows and validates the inherited compact fallback
- **GIVEN** the effective lease TTL is 600 seconds and the environment does not explicitly set a compact budget
- **WHEN** the dashboard shows the inherited compact budget or validates clearing an explicit dashboard override
- **THEN** it uses 600 seconds for both display and validation

#### Scenario: Direct transport fallback shares the compact deadline
- **GIVEN** the direct native transport becomes unavailable after consuming part of the compact budget
- **WHEN** the direct Python fallback is attempted
- **THEN** the fallback and its response body have only the remaining time

#### Scenario: Compact deadline expires before SOCKS response headers
- **GIVEN** a routed compact request opens a per-attempt Python SOCKS session
- **WHEN** its total deadline expires before the response transfers ownership of the session
- **THEN** the attempt closes the session

#### Scenario: routed fallback shares the compact deadline
- **GIVEN** the first endpoint fails before dispatch after consuming part of the compact budget
- **WHEN** the next endpoint is attempted

- **THEN** the fallback and its response body have only the remaining time

#### Scenario: explicit smaller compact budget caps the core client
- **GIVEN** an operator configures `compact_request_budget_seconds` below the default
- **WHEN** the core compact client starts an upstream call
- **THEN** the aiohttp total timeout does not exceed the configured compact budget
- **AND** a smaller per-request remaining-budget override shortens it further
- **AND** cancellation and timeout settlement remain unchanged

#### Scenario: compact idle and total deadlines remain independent
- **GIVEN** a compact request may have a remaining total-timeout override
- **WHEN** the core compact client starts an SSE upstream call
- **THEN** the overall request deadline uses the configured compact budget shortened by any smaller per-request override
- **AND** the SSE idle deadline uses that explicit override, or `stream_idle_timeout_seconds` when no override is present
