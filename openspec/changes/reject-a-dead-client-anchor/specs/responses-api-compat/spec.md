## ADDED Requirements

### Requirement: A client anchor on an unreachable owner is rejected, not deferred

For a client-supplied HTTP bridge anchor, if its owner cannot return within the request
budget, the proxy MUST retire the owner and return unmasked HTTP 404 with code
`bridge_previous_response_not_found`. This applies only without safe account-neutral replay
or file ownership. The error MUST advise resending the conversation or starting a new one
and MUST NOT enter pre-submit replay. Recoverable owners and proxy-injected anchors MUST
retain their existing handling.

#### Scenario: Client anchor on a durably unavailable owner

- **GIVEN** a bridged thread whose owner account is paused
- **WHEN** the client resumes it with its own `previous_response_id`
- **THEN** the response is an explicit previous-response rejection, not a retryable
  owner-unavailable failure
- **AND** the message tells the client to resend the conversation or start a new one
- **AND** the owner is retired

#### Scenario: The client's recovery binds elsewhere

- **GIVEN** that rejection has retired the owner
- **WHEN** the client resends the same thread without an anchor
- **THEN** the request is served on a healthy account

#### Scenario: The client retries the retired anchor

- **GIVEN** the durable lookup marks the client's continuity owner as retired
- **WHEN** the client retries with its anchor and no different owner or file requirement applies
- **THEN** the response is HTTP 404 with code `bridge_previous_response_not_found`

#### Scenario: A peer rejects a retired client anchor

- **WHEN** the peer owner returns the terminal dead-anchor 404 before forwarding any events
- **THEN** the origin returns that error without creating a local session

#### Scenario: A client anchor cannot be retired on this path

- **WHEN** the client provides a verified portable full resend or the request requires a file owner
- **THEN** the existing replay or file-owner routing rules apply

#### Scenario: Owner returning inside the budget

- **WHEN** the unavailable owner carries a reset horizon before the request's deadline
- **THEN** no rejection is issued and the existing behaviour is unchanged

#### Scenario: Proxy-injected anchor

- **WHEN** the anchor was injected by the proxy rather than sent by the client
- **THEN** the rebinding path handles it and no rejection is issued

### Requirement: A retirement race answers terminally for every racer

A continuity owner retirement call MUST report the owner's current retirement state, including
when another caller already retired the same owner. Duplicate client requests in that race
MUST receive the same terminal rejection. The call MUST report false if the owner recovered,
can return within the request budget, or the session was removed.

#### Scenario: The loser of the race

- **GIVEN** two requests holding the same pre-retirement lookup
- **WHEN** the first retires the owner and the second's compare-and-set matches nothing
- **THEN** both are told the owner is retired
- **AND** the marker is written once

#### Scenario: Kept, not retired

- **WHEN** the owner recovered, or its reset horizon falls inside the deadline
- **THEN** the call reports the owner as not retired
