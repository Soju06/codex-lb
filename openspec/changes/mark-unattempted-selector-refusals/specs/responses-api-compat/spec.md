## ADDED Requirements

### Requirement: Proven unattempted selector refusal metadata
Raw HTTP Responses refusals MAY include `X-Codex-LB-No-Upstream-Attempt: 1`
only when the local selector refuses before any upstream attempt for the
whole request. Selecting any account MUST permanently retire eligibility
before freshness work can contact upstream, including an OAuth token
exchange. A prior attempt MUST permanently disqualify later selector
failures. The proxy MUST preserve existing status codes and JSON/SSE error
bodies.

#### Scenario: Initial selector refuses a raw request
- **WHEN** the selector refuses before any upstream attempt on a raw HTTP Responses request
- **THEN** the response carries the proof header without changing its existing status or JSON/SSE body

#### Scenario: An earlier upstream attempt precedes refusal
- **WHEN** any upstream attempt has begun and the selector later cannot choose another account
- **THEN** the response MUST NOT carry the proof header

#### Scenario: Upstream effects are uncertain
- **WHEN** an upstream quota response, timeout, disconnect or unknown-effect failure occurs
- **THEN** the response MUST NOT carry the proof header

#### Scenario: Refresh precedes a selector refusal
- **WHEN** an account is selected and freshness work may exchange tokens before a later selector refusal
- **THEN** the response MUST NOT carry the proof header, even if no Responses generation began

#### Scenario: Weekly quota discovery precedes refusal
- **WHEN** weekly-first selection requests or joins a provider quota refresh and subsequently refuses the request
- **THEN** the response omits the proof header, including when the refresh outlives the selection deadline
- **AND** a refusal based entirely on cached quota remains eligible for the header

### Requirement: Selector refusal proof is local and does not change replay policy

The proxy MUST NOT infer proof from an error code, upstream payload or
header, or client-supplied metadata. Bridge and forwarded paths without
whole-request proof MUST remain unmarked. Header absence means unknown
and MUST NOT imply dispatch or safety to replay. The header MUST NOT change
replay policy.

#### Scenario: Upstream or client spoofs selector-looking metadata
- **WHEN** upstream or client metadata contains a selector-looking error or proof value
- **THEN** the proxy MUST NOT treat it as trusted local proof
