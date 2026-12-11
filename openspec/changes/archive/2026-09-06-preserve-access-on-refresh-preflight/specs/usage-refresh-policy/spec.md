## ADDED Requirements

### Requirement: Ordinary refresh preflight may retain an unexpired access token

When an ordinary non-forced freshness preflight for an active account receives
a permanent refresh-credential-only error, it MUST re-read the persisted account
before recovering. It MAY continue the same request using that row's stored
access token only when the row is `reauth_required` and the access token has a
known expiry strictly in the future. The persisted warning MUST match the
refresh error's canonical reason; a synthesized terminal-status error MUST NOT
mask a different session-invalidated warning. The supported refresh-only errors MUST be
`refresh_token_expired`, `refresh_token_reused`, `refresh_token_invalidated`,
`invalid_refresh_token`, and `invalid_grant`.

Recovery MUST NOT clear the refresh warning, rewrite credentials or
`last_refresh`, make an additional upstream probe, or change account ownership.
The upstream resource request MUST still authenticate the token normally.
Forced refresh callers MUST retain the failed refresh result, including when
they share an exchange with a recovering ordinary caller. Transient failures,
unknown or elapsed expiry, missing accounts, paused/deactivated state, and
session/account invalidation MUST NOT qualify for this recovery.

#### Scenario: First request uses the remaining access-token lifetime

- **GIVEN** an active account with stale refresh metadata and an unexpired access token
- **WHEN** ordinary Responses preflight receives `refresh_token_invalidated`
- **THEN** the guarded refresh failure persists `reauth_required`
- **AND** that same request may reach upstream with the stored access token
- **AND** a successful upstream response is returned without changing credentials

#### Scenario: Forced and ordinary callers share only the refresh result

- **GIVEN** ordinary and forced callers sharing one failing refresh exchange
- **WHEN** the ordinary caller can retain an unexpired stored access token
- **THEN** only the ordinary caller recovers
- **AND** the forced caller still receives the permanent refresh failure

#### Scenario: Dashboard and automation use ordinary freshness preflight

- **WHEN** the dashboard reset-credit read or an automation ping starts with an active account whose refresh credential is rejected
- **THEN** it may send the retained access token only to the same account's resource request under the ordinary preflight rules
- **AND** a dashboard reset-credit read whose resource request returns HTTP 401 must surface the forced-refresh failure
- **AND** an automation whose concurrent account update recorded session invalidation must keep that warning and skip dispatch on that account

#### Scenario: No usable stored access token

- **WHEN** the fresh row is absent, not `reauth_required`, or has unknown or elapsed access-token expiry
- **THEN** the ordinary preflight propagates its original refresh failure

#### Scenario: Authentication rejection remains authoritative

- **WHEN** the resource endpoint rejects the retained access token
- **THEN** forced refresh recovery MUST NOT return that token as a successful refresh
- **AND** the existing authentication failure or safe failover path applies

#### Scenario: Non-refresh-credential failures do not qualify

- **WHEN** refresh fails transiently or reports account/session invalidation
- **THEN** the preflight propagates the failure without access-token recovery

## MODIFIED Requirements

### Requirement: Proactive active account credential refresh

Codex-LB SHALL periodically refresh account credentials in the background when an account's last refresh is older than a configured maximum age. Accounts with status `active` or `paused` SHALL be eligible for proactive credential refresh; accounts with status `reauth_required` or `deactivated` SHALL NOT be selected. Proactive credential refresh MUST NOT change a paused account's status or routing eligibility: a paused account remains in `paused` status and excluded from request routing regardless of refresh outcome, including after a permanent refresh failure. The proactive refresh scheduler SHALL be enabled by default with zero required configuration. Whether a refresh pass runs SHALL be decided by the dashboard setting `auth_guardian_enabled` (a nullable `dashboard_settings` column; NULL inherits the deprecated `CODEX_LB_AUTH_GUARDIAN_ENABLED` environment variable, then the default `true`), exposed with provenance on `GET`/`PUT /api/settings`. The scheduler loop SHALL always start; each refresh pass SHALL read the effective value from the dashboard-settings snapshot at the start of the pass and SHALL skip the pass while it is `false`, so a change made in the dashboard applies on the next pass on every replica without a restart. The multi-replica leader guard remains a precondition for any refresh work.

#### Scenario: Idle active account becomes stale

- **GIVEN** an account has status `active`
- **AND** its `last_refresh` is older than the configured Auth Guardian max age
- **WHEN** Auth Guardian runs on the elected leader
- **THEN** Codex-LB force-refreshes that account without requiring request traffic to select it first

#### Scenario: Idle paused account keeps its refresh token alive

- **GIVEN** an account has status `paused`
- **AND** its `last_refresh` is older than the configured Auth Guardian max age
- **WHEN** Auth Guardian runs on the elected leader
- **THEN** Codex-LB force-refreshes that account's credentials
- **AND** the account's status remains `paused`
- **AND** the account remains excluded from request routing

#### Scenario: Idle paused account stays paused on permanent refresh failure

- **GIVEN** an account has status `paused`
- **AND** its `last_refresh` is older than the configured Auth Guardian max age
- **WHEN** Auth Guardian runs on the elected leader and refresh fails permanently
- **THEN** the account's status remains `paused` without recording a permanent deactivation reason
- **AND** the account remains excluded from request routing

#### Scenario: Known-bad credentials are not refreshed

- **GIVEN** an account has status `reauth_required` or `deactivated`
- **AND** its `last_refresh` is older than the configured Auth Guardian max age
- **WHEN** Auth Guardian selects refresh candidates
- **THEN** the account is not selected

#### Scenario: Guardian runs on a default install

- **GIVEN** a single-replica deployment with no `CODEX_LB_AUTH_GUARDIAN_*` configuration and no dashboard value for `auth_guardian_enabled`
- **WHEN** the Auth Guardian scheduler is built
- **THEN** the scheduler is enabled and its passes run

#### Scenario: Dashboard pause applies on the next pass without a restart

- **GIVEN** the scheduler was started with `auth_guardian_enabled` effectively `true`
- **WHEN** an operator sets `auth_guardian_enabled` to `false` in the dashboard
- **THEN** the next refresh pass skips without refreshing any account
- **AND** when the operator sets it back to `true` (or clears it so the inherited `true` applies) the pass after that refreshes stale accounts again
- **AND** no replica was restarted

#### Scenario: Environment alias applies only while the dashboard value is unset

- **GIVEN** `CODEX_LB_AUTH_GUARDIAN_ENABLED=false` and no dashboard value
- **WHEN** an operator sets `auth_guardian_enabled` to `true` in the dashboard
- **THEN** refresh passes run and `provenance.auth_guardian_enabled.source` is `dashboard`
- **AND** clearing the dashboard value returns to the environment value (`source` `env`)
