## ADDED Requirements

### Requirement: Registered turn-state ownership precedes HTTP Responses source routing

HTTP Responses MUST give API-key-scoped subscription turn-state evidence
precedence over model sources, even without a previous response ID. The
bridge MUST apply its existing recovery policy to a missing alias or a
retired owner and fail closed if the required owner is missing without
retirement evidence.

#### Scenario: Registered turn state with a source model

- **GIVEN** a registered turn-state owner and a source model
- **WHEN** a Responses request supplies that token without a previous response ID
- **THEN** the subscription owner receives the request even if the source is disabled

#### Scenario: The alias is missing but the latest turn state matches

- **WHEN** the bridge receives a turn-state token with no alias row
- **AND** a durable session in the same API-key scope records the token as its latest turn state
- **THEN** the subscription bridge resolves the session before any model source can receive the request

#### Scenario: The turn-state owner was retired

- **WHEN** a durable turn-state lookup records retirement
- **THEN** the bridge runs its ordinary recovery without sending the request to a model source

#### Scenario: Latest turn state matches distinct account owners

- **GIVEN** no alias row exists for the requested turn-state token
- **AND** eligible durable sessions in the same API-key scope record the token for different accounts
- **WHEN** HTTP Responses resolves the turn-state owner
- **THEN** it fails closed with `continuity_owner_conflict` before dispatch

#### Scenario: A retired row also records a live owner's latest turn state

- **WHEN** same-scope durable rows record the token and only one has a live owner
- **THEN** the bridge preserves the live owner even if the retired row is newer
