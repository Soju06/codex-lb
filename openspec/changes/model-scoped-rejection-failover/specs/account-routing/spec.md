## MODIFIED Requirements

### Requirement: Upstream rejections of the request payload are account neutral

Payload-wide rejections that would reproduce identically on every account MUST leave account health unchanged. The proxy MUST decide membership from the classified message, not the `invalid_request_error` code alone, and require HTTP 400 when a status is known. Exact `model_not_found` is model-scoped when it reaches health classification, regardless of status. Code-less legacy entitlement messages remain status-scoped; generic HTTP 5xx normalization to `server_error` keeps existing health handling. Neutrality MUST be logged and MUST NOT change failure classification, failover, or client status/body.

#### Scenario: Missing-tool-output rejection leaves account health untouched

- **GIVEN** account A is selected for input with a tool call missing its matching tool output
- **WHEN** upstream returns HTTP 400 `invalid_request_error` with a missing-tool-output message
- **THEN** account A receives no transient error, rate-limit, quota, or permanent-failure update
- **AND** the original non-retryable error is surfaced unchanged

#### Scenario: Repeated client payload rejection cannot starve unrelated sessions

- **GIVEN** one client repeatedly re-sends the same payload rejected for missing tool output
- **WHEN** those requests are served by accounts shared with other sessions
- **THEN** no serving account enters error backoff because of that payload
- **AND** a session hard-pinned to one of those accounts is not failed with a saturated-hard-affinity selection error caused by that payload

#### Scenario: Model-entitlement rejection leaves account health untouched

- **GIVEN** account A is selected for a model it is not entitled to use
- **WHEN** upstream returns the legacy message with no upstream code or type and HTTP 400 (locally normalized to `upstream_error` or `invalid_request_error`), or a statusless stream frame
- **THEN** account A receives no health penalty
- **AND** the skip is logged

#### Scenario: Model-entitlement rejection still fails over

- **GIVEN** account A returned the model-entitlement rejection for the requested model
- **WHEN** the proxy classifies that failure
- **THEN** the classification and failover decision remain unchanged, so an account with a different entitlement is still attempted
- **AND** status and body returned when every attempt is exhausted remain unchanged

#### Scenario: A model no source can serve cannot poison subscription accounts

- **GIVEN** a model resolves to no enabled source and therefore reaches subscription account selection
- **WHEN** a client polls repeatedly and every subscription account returns the legacy entitlement rejection
- **THEN** no serving account enters error backoff because of those rejections
- **AND** unrelated traffic hard-pinned to those accounts is not denied with a continuity-owner-unavailable or no-available-accounts selection error caused by them

#### Scenario: Exact model_not_found code is health-neutral

- **GIVEN** account A is selected
- **WHEN** health classification receives exact code `model_not_found` with a non-400 status
- **THEN** account A receives no transient error, rate-limit, quota, or permanent-failure update

#### Scenario: Model-entitlement rejection still penalizes the account

- **GIVEN** account A is selected and no exact `model_not_found` code is present
- **WHEN** upstream returns a non-400 failure with the legacy entitlement message
- **THEN** account A's existing health penalty remains in effect; only HTTP 400 qualifies for legacy message-based neutrality

#### Scenario: A genuine upstream failure still penalizes the account

- **GIVEN** account A is selected
- **WHEN** upstream returns `upstream_error` with a different message
- **THEN** account A receives the existing health penalty

## ADDED Requirements

### Requirement: Compact model rejection failover preserves payload ownership

Compact `model_not_found` failover MUST require the serialized compact body to pass the account-neutral replay check. Non-neutral compact requests MUST stay on the selected account; the rejection remains health-neutral.

#### Scenario: Non-neutral compact request stays on its account

- **GIVEN** a compact payload contains an account-bound reasoning item
- **WHEN** the selected account returns `model_not_found` and another account is eligible
- **THEN** the request is not sent to another account
- **AND** the original model rejection is returned without an account-health penalty

#### Scenario: Neutral compact request may use another entitlement

- **GIVEN** a compact payload passes the account-neutral replay check
- **WHEN** the selected account returns `model_not_found` before output and another account is eligible
- **THEN** bounded failover may select that account without penalizing the rejected account
