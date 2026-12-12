## ADDED Requirements

### Requirement: Terminal transcript persistence has a live-delivery bound

The HTTP bridge MUST bound optional terminal transcript persistence. On timeout,
it MUST queue the terminal event and end marker without waiting, attempt
owner-fenced settlement, and keep the spool incomplete. An append observed
within the bound MUST schedule attempt-fenced finalization; only a successful
finalization makes the spool replayable. Removing the in-memory operation
context MUST still require fallback settlement.

#### Scenario: Busy transcript writer does not hold live completion

- **GIVEN** an acknowledged HTTP-bridge operation has selected a terminal event
- **AND** its transcript drain or terminal append does not finish within the bound
- **WHEN** the persistence bound expires
- **THEN** the terminal event and end-of-stream marker are queued
- **AND** fallback settlement keeps the event spool incomplete
- **AND** reconnect recovery does not replay the partial transcript

#### Scenario: Timely terminal append remains replayable

- **WHEN** terminal transcript drain and append finish within the bound
- **THEN** the terminal event and intended operation state are persisted
- **AND** the proxy schedules attempt-fenced finalization
- **AND** successful finalization makes the completed event spool eligible for replay

### Requirement: Spool shutdown owns pending terminal writes

On close, the spooler MUST await retained appends without cancelling them. It
MUST cancel pending finalization tasks and await them rather than abandon them.
It MUST warn and continue waiting if tasks remain after the close bound.

#### Scenario: Shutdown owns a terminal write pending past the bound

- **GIVEN** a retained terminal append or a finalization task is still using the transcript writer
- **WHEN** the event spooler closes and the persistence bound expires
- **THEN** the spooler logs a warning naming the still-pending tasks
- **AND** the spooler awaits those tasks to completion before close returns
- **AND** a retained append does not receive cancellation from close

### Requirement: Terminal writes use a dispatch fence

The fence for late or duplicate writes MUST use a durable marker recording the
dispatch's terminal-write progress, not the incomplete spool or the terminal
operation state. A fresh dispatch MUST start unfenced.

#### Scenario: Ordinary completion stays replayable under state-before-append ordering

- **GIVEN** the proxy published the terminal operation state before appending
- **AND** the operation's event spool is therefore still incomplete
- **WHEN** its terminal transcript append runs within the bound
- **THEN** the append is not refused as an already-settled write
- **AND** the finalized operation is eligible for replay with its events persisted

#### Scenario: Late write after fallback settlement is refused

- **GIVEN** fallback settlement published a terminal outcome for a dispatch
- **WHEN** the abandoned terminal append later reaches the transcript writer
- **THEN** the append is refused and the settled outcome is preserved verbatim
- **AND** finalization cannot make the settled operation replayable

#### Scenario: Duplicate terminal write cannot rewrite a recorded outcome

- **GIVEN** a terminal transcript append already committed for a dispatch
- **WHEN** a second terminal append arrives with a conflicting outcome
- **THEN** the recorded state and response identity are preserved
- **AND** the pending attempt-fenced finalization still succeeds

#### Scenario: Late cleanup cannot strand a newer terminal attempt

- **GIVEN** a terminal append was abandoned at its bound and settled
- **AND** a newer attempt for the same operation registered its own spooler state
- **WHEN** the abandoned attempt's cleanup finally runs
- **THEN** the newer attempt keeps its spooler state
