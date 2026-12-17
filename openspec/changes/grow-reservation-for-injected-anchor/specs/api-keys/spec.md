## ADDED Requirements

### Requirement: Bridge-injected anchors grow the API-key reservation before dispatch

When the HTTP bridge injects its own `previous_response_id` into a request
whose API-key reservation was taken from the client's body, the bridge MUST
grow the persisted reservation to the budget of the anchored request before
the frame is dispatched upstream. Each item MUST grow to what admission would
reserve for that budget, bounded by the limit's remaining room, so the growth
MUST NOT refuse an admitted request.

#### Scenario: A delta turn anchored by the bridge is reserved like an anchored turn

- **GIVEN** a limited API key and a durable HTTP bridge session whose latest
  response is `resp_1`
- **AND** the client sends a delta-only follow-up without `previous_response_id`
- **WHEN** the bridge injects `previous_response_id = resp_1`
- **THEN** before the frame is sent upstream the persisted reservation holds
  the conservative default input budget plus the default output budget

#### Scenario: Growth stays within the remaining limit room

- **GIVEN** an admitted reservation for a limit whose remaining room is smaller
  than the anchored budget
- **WHEN** the bridge grows the reservation
- **THEN** the reservation grows only up to the limit's maximum
- **AND** the request is not refused

#### Scenario: Requests without a bridge-injected anchor keep their admission budget

- **WHEN** a request is dispatched without a bridge-injected anchor
- **THEN** its reservation keeps the budget reserved at admission

### Requirement: Reservation growth is additive and keeps settlement exact

Reservation growth MUST NOT shrink an item and MUST NOT change a reservation
that is already settled or released. Final settlement MUST still adjust every
item from its persisted reserved value to the actual completed usage exactly
once. If the growth fails, the request MUST keep its admitted reservation and
continue.

#### Scenario: Settlement starts from the grown value

- **GIVEN** a reservation grown after a bridge-injected anchor
- **WHEN** the request completes
- **THEN** each limit is charged the actual completed usage, without the growth
  left behind

#### Scenario: A settled reservation does not grow

- **GIVEN** a reservation that is already released
- **WHEN** growth is requested for it
- **THEN** its items and limit counters are unchanged

#### Scenario: A failed growth keeps the request going

- **WHEN** growing the reservation fails
- **THEN** the request continues with its admitted reservation

### Requirement: A cancellation during growth leaves no pre-dispatch operation behind

If the request is cancelled while its reservation grows, the bridge MUST roll
back the operation it recorded for the request before the cancellation
propagates, because no frame was sent.

#### Scenario: A cancelled growth rolls back the pre-dispatch operation

- **GIVEN** a durable HTTP bridge request whose operation is recorded and whose
  frame has not been sent
- **WHEN** the request is cancelled while its reservation grows
- **THEN** the recorded operation is rolled back before the cancellation
  propagates
- **AND** an identical retry is not refused as possibly still running
