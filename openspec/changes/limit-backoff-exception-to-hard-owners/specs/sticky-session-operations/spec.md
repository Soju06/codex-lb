## MODIFIED Requirements

### Requirement: Required continuity-owner selection failures are explicit

Selection MUST distinguish a proven continuity owner from a preference or a
routing restriction. An otherwise eligible hard owner's sole candidate MAY
bypass transient error-count backoff during fallback selection. Selection
MUST preserve account identity and honor persistent unavailability, scope,
policy, and admission limits.

#### Scenario: Required owner is unavailable while another account is healthy

- **GIVEN** a follow-up has proven account A as its continuity owner
- **AND** account B remains available for unrelated traffic
- **WHEN** account A no longer exists or is unavailable after supported selection reloads
- **THEN** selection returns `continuity_owner_unavailable`
- **AND** only this typed selection result for the required owner is translated by the HTTP bridge to `previous_response_owner_unavailable` unless verified replay applies
- **AND** it does not select account B as the unchanged continuation owner

#### Scenario: Required owner conflicts with selection policy

- **GIVEN** a follow-up has proven account A as its continuity owner
- **WHEN** account A is outside the request's model, API-key, security, authorization, or routing policy
- **THEN** selection returns `continuity_owner_policy_conflict` or the existing more-specific policy code
- **AND** the bridge does not convert that result into replay permission

#### Scenario: Soft prompt-cache follow-up has durable continuity provenance

- **GIVEN** a soft prompt-cache follow-up resolves durable account A and a latest turn state
- **AND** a stale local lane for the same prompt-cache key uses account B
- **WHEN** the bridge reuses or creates the follow-up lane
- **THEN** it rejects the stale account-B lane and requires account A
- **AND** account selection cannot fall back to B before verified replay proof applies

#### Scenario: Soft prompt-cache first turn changes model

- **GIVEN** a first-turn request reuses a soft prompt-cache key whose durable row was written for another model
- **AND** the request carries no previous-response, turn-state, or session-header continuation
- **WHEN** the bridge isolates the incompatible durable lane
- **THEN** it does not make the stale durable account a required continuity owner
- **AND** ordinary first-turn account selection remains available

#### Scenario: Required owner reaches a local capacity cap

- **WHEN** a required owner reaches `account_stream_cap` or `account_response_create_cap`
- **THEN** selection preserves that code and its `429` classification
- **AND** bounded local-cap recovery remains available

#### Scenario: Failure occurs after the owner was selected

- **GIVEN** the required continuity owner was selected successfully
- **WHEN** token refresh, authentication, connection, timeout, or another transport step fails
- **THEN** the failure retains its ordinary authentication or upstream classification
- **AND** it is not rewritten to `previous_response_owner_unavailable`

#### Scenario: Transient backoff on a proven hard owner

- **GIVEN** an explicit ownership constraint, proven continuity, or a hard sticky mapping resolves account A
- **AND** account A is otherwise eligible
- **WHEN** transient error-count backoff is the only obstacle to selecting A
- **THEN** the selection may return A without changing the owner

#### Scenario: Account restriction does not establish ownership

- **GIVEN** account A is in transient error-count backoff
- **WHEN** an ordinary preference or single-account setting restricts the candidate pool to A
- **THEN** that attempt MUST respect A's normal error backoff
- **AND** an ordinary preference may fall back to a healthy account under the existing rules
