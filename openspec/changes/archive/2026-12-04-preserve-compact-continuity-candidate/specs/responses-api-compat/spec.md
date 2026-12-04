## ADDED Requirements

### Requirement: Compact owner-miss selection preserves the scoped continuity candidate

On a previous-response owner lookup miss, compact MUST establish uniqueness within the API key's account scope before model and availability filtering. If exactly one continuity candidate exists, compact MUST require that account. If zero or multiple candidates exist, compact MUST settle any API-key reservation it owns before reporting `previous_response_owner_unavailable`, without selecting an account or dispatching upstream.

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
