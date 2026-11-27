# account-routing Delta

## MODIFIED Requirements

### Requirement: Stale in-memory account sessions must not stay routable

The service MUST remove accounts from routing when they are paused, deleted,
marked `reauth_required`, or otherwise made unavailable by a permanent
credential/session failure. This applies even when a long-lived in-memory HTTP
bridge session still holds an older `ACTIVE` account object. When the account
is successfully imported, re-authenticated, or reactivated, the service MUST
clear the in-memory unavailable marker. The routing-unavailable state MUST be
derived from persisted account status and MUST converge on every replica
within the cache-invalidation bus bound (marks and clears both propagate);
bridge-session reuse checks MUST NOT add per-request database reads; sessions
pinned to a deleted account MUST NOT be reused on any replica. A local
unavailable mark set while a snapshot refresh is in flight MUST survive that
refresh: a refresh MUST NOT clear marks it could not have observed as committed
status when its database read started.

An account whose committed status is `RATE_LIMITED` or `QUOTA_EXCEEDED` MUST
also be treated as routing-unavailable for bridge-session reuse when its reset
horizon is far: the persisted `reset_at` is unknown, or lies more than 600
seconds in the future. An exhaustion whose reset is at most 600 seconds away
MUST remain reusable, so a short cooldown keeps its warm session. This
distinction MUST be derived from the same persisted snapshot (status plus
`reset_at`) as the permanent-statuses rule, MUST NOT change account selection
or eligibility, and MUST clear itself once the committed status is routable
again.

#### Scenario: Stale bridge session is not reused after account becomes unavailable

- **GIVEN** an HTTP bridge session was created while account A was active
- **AND** account A is later marked unavailable for routing
- **WHEN** a subsequent bridge request looks for a reusable session
- **THEN** the stale session for account A is not reused

#### Scenario: Bridge session is released when the account's window reset is far away

- **GIVEN** an HTTP bridge session was created while account A was active
- **AND** account A is committed `RATE_LIMITED` or `QUOTA_EXCEEDED` with `reset_at` more than 600 seconds away, or with no `reset_at`
- **WHEN** a subsequent bridge request looks for a reusable session
- **THEN** the session for account A is not reused
- **AND** the request re-enters normal selection and is served by the next eligible account

#### Scenario: Bridge session survives a short cooldown

- **GIVEN** an HTTP bridge session was created while account A was active
- **AND** account A is committed `RATE_LIMITED` or `QUOTA_EXCEEDED` with `reset_at` at most 600 seconds away
- **WHEN** a subsequent bridge request looks for a reusable session
- **THEN** the session for account A is still reused

#### Scenario: Window reset restores reusability without an explicit clear

- **GIVEN** account A was released from bridge-session reuse by a far window reset
- **WHEN** the usage refresher commits account A as routable again
- **THEN** the routing-unavailable derivation reports account A as reusable on every replica within the cache-invalidation bus bound
- **AND** no explicit clear is required

#### Scenario: Re-authentication clears routing-unavailable state

- **GIVEN** account A was marked unavailable after a credential/session failure,
  including on a replica other than the one handling the re-authentication
- **WHEN** the re-authentication succeeds
- **THEN** the routing-unavailable marker is cleared on every replica within the
  cache-invalidation bus bound
- **AND** a bridge session for account A becomes reusable again
