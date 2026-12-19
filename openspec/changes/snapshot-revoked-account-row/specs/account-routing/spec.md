## ADDED Requirements

### Requirement: Revoked-token stream rejection retires refresh-warning accounts safely

Checking repaired credentials after a `token_revoked` stream error MUST read account columns inside the open session. For unchanged `reauth_required` rows, the proxy MUST CAS-upgrade `deactivation_reason` to `token_revoked`, invalidate `_selection_inputs_cache` on win, fence local routing updates by per-account generation, and emit a routing bump even if an intervening state change suppresses the local mark.

#### Scenario: Detached session row with refresh warning upgrades to token_revoked

- **GIVEN** forced refresh set `reauth_required` with `refresh_token_invalidated` before a `401 token_revoked` stream error settled
- **AND** the repository session detaches the ORM instance upon exit
- **WHEN** `_clear_revoked_routing_block_if_repaired` evaluates the account with unchanged credentials
- **THEN** it reads the row inside the open session without raising `DetachedInstanceError`
- **AND** it CAS-upgrades `deactivation_reason` to `token_revoked`, marks the account routing-unavailable, and invalidates `_selection_inputs_cache`

#### Scenario: Concurrent credential repair is not blocked by stale token_revoked settlement

- **GIVEN** an account row is `reauth_required` with `refresh_token_invalidated` when `token_revoked` is handled
- **AND** a concurrent re-authentication wins the CAS or rotates the stored credentials
- **WHEN** `_clear_revoked_routing_block_if_repaired` finishes evaluating the row
- **THEN** it does not mark the account routing-unavailable
- **AND** an `active` row with rotated credentials clears any existing routing block
