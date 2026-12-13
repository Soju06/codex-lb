## ADDED Requirements

### Requirement: Compact owner-miss selection preserves the scoped continuity candidate

On a previous-response owner lookup miss, compact MUST use a known turn-state owner and reject conflicting owners; when neither turn-state nor previous-response ownership is resolved, an account-pinned file request remains strict and MUST fail closed with `previous_response_owner_unavailable`. Only when no known owner or hard continuity boundary blocks fallback MUST compact infer an owner before model and availability filtering. A scoped key uses its assigned accounts. A keyless request or an unscoped key uses the full account pool. Compact MUST require the sole candidate. For zero or multiple candidates, direct compact MUST attempt to settle any reservation it owns without dispatch and return HTTP 502 `previous_response_owner_unavailable` when settlement or fail-safe release succeeds; if both settlement and fail-safe release fail, direct compact MUST return HTTP 502 `usage_settlement_failed` and leave the durable reservation for stale-reservation reclamation. A forwarded bridge receiver rejecting before HTTP 200 MUST return HTTP 502 `previous_response_owner_unavailable` and preserve origin reservation cleanup ownership.

#### Scenario: Routing eligibility hides a possible owner

- **GIVEN** two scoped continuity candidates and only one routable account
- **WHEN** direct compact cannot resolve the previous response owner
- **THEN** it returns HTTP 502 with error code `previous_response_owner_unavailable`

#### Scenario: Unconfirmed reservation release on direct compact owner miss

- **GIVEN** a direct compact request with an owned API-key reservation and zero or multiple continuity candidates
- **WHEN** direct compact cannot resolve the previous response owner and both reservation settlement and fail-safe release fail
- **THEN** it returns HTTP 502 with error code `usage_settlement_failed` without dispatch
- **AND** the durable reservation remains accounted for until stale-reservation reclamation

#### Scenario: No possible owner on the forwarded bridge

- **GIVEN** a forwarded terminal compact request with an origin API-key reservation and no continuity candidates
- **WHEN** the forwarded compact receiver cannot resolve the previous response owner before acknowledging HTTP 200
- **THEN** it returns HTTP 502 with error code `previous_response_owner_unavailable` and preserves the reservation for origin cleanup

#### Scenario: One possible owner

- **GIVEN** exactly one scoped continuity candidate
- **WHEN** compact selects an account after the owner lookup misses
- **THEN** it passes that candidate as the required account for the anchored request
