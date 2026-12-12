## ADDED Requirements

### Requirement: Terminal-append bound leaves the durable append running

When the terminal transcript persistence bound expires, or the caller waiting
on it is cancelled, the event spooler MUST stop waiting and MUST NOT cancel the
terminal append task, which stays owned by the spooler until it commits or
fails. On bound expiry the caller MUST receive the not-persisted, settlement-
required result within the bound; on caller cancellation the cancellation MUST
propagate. A late commit of that append MUST NOT make the transcript replayable
or rewrite a settled outcome.

#### Scenario: Bound expires while the append holds the SQLite writer

- **GIVEN** a terminal append holds a write transaction and is awaiting a statement
- **WHEN** the persistence bound expires
- **THEN** the caller receives a not-persisted, settlement-required result
- **AND** the append is not cancelled and runs to completion
- **AND** another connection can then take the SQLite writer slot

#### Scenario: Caller cancelled while the append holds the SQLite writer

- **GIVEN** a terminal append holds a write transaction and is awaiting a statement
- **WHEN** the caller waiting on the bound is cancelled
- **THEN** the cancellation propagates to the caller
- **AND** the append is not cancelled and runs to completion
- **AND** another connection can then take the SQLite writer slot

#### Scenario: Shutdown drains a retained terminal append

- **GIVEN** a terminal append is still running after its caller stopped waiting
- **WHEN** the event spooler closes for shutdown
- **THEN** the spooler waits for the append to finish without cancelling it
- **AND** the append releases the SQLite writer slot before the spooler closes
