## ADDED Requirements

### Requirement: Compact owner-miss selection preserves the scoped continuity candidate

On a previous-response owner lookup miss, compact MUST use a known turn-state or file owner and reject conflicting owners. Only when neither is known MUST it infer an owner before model and availability filtering. A scoped key uses its assigned accounts. A keyless request or an unscoped key uses the full account pool. Compact MUST require the sole candidate. For zero or multiple candidates it MUST settle any reservation it owns and return `previous_response_owner_unavailable` without dispatch.

#### Scenario: Routing eligibility hides a possible owner

- **GIVEN** two scoped continuity candidates and only one routable account
- **WHEN** direct compact cannot resolve the previous response owner
- **THEN** it returns HTTP 502 with error code `previous_response_owner_unavailable`

#### Scenario: No possible owner on the forwarded bridge

- **GIVEN** a forwarded terminal compact request with an API-key reservation and no continuity candidates
- **WHEN** compact cannot resolve the previous response owner
- **THEN** it releases the reservation before returning HTTP 200 with a terminal `response.failed` event whose error code is `previous_response_owner_unavailable`

#### Scenario: One possible owner

- **GIVEN** exactly one scoped continuity candidate
- **WHEN** compact selects an account after the owner lookup misses
- **THEN** it passes that candidate as the required account for the anchored request
