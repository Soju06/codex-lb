## ADDED Requirements

### Requirement: HTTP bridge excludes connections rejected at their upstream lifetime limit
Upon receiving an upstream WebSocket `error` or `response.failed` event with error code `websocket_connection_limit_reached`, the HTTP bridge SHALL fence the affected generation before asynchronous matching or settlement. It MUST NOT dispatch another request to that generation. The fence SHALL NOT be inferred from a generic close or elapsed time.

#### Scenario: Idle expiration precedes the next HTTP image turn
- **WHEN** the upstream expiration event matches no pending request on an idle bridge
- **THEN** the bridge SHALL retire the affected generation without waiting for an upstream close frame
- **AND** the next eligible HTTP request SHALL use a fresh generation through normal bridge ownership and admission

#### Scenario: Expiration matches a request on a shared bridge
- **WHEN** the upstream expiration event matches a pending request
- **THEN** the matched request SHALL receive its upstream terminal through the existing terminal path
- **AND** remaining pending requests SHALL be settled once without a transport-driven replay, preserving the existing account and continuity ownership checks
- **AND** a reserved or queued send that has not reached the socket MUST NOT dispatch to the expired generation

#### Scenario: A replacement does not overtake pre-dispatch rollback
- **GIVEN** an earlier admitted request still needs to roll back a never-dispatched operation under the expired generation’s owner epoch
- **WHEN** a later same-key request attempts to create a replacement generation
- **THEN** the replacement MUST wait for predecessor resource closure within normal request and capacity bounds
- **AND** predecessor settlement MUST NOT hold the dispatch lock while waiting for the rollback
