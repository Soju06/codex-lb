## ADDED Requirements

### Requirement: Online migration revision progress

Online upgrades MUST log each revision and direction before execution and its elapsed seconds on completion or failure. Progress MUST omit SQL, parameters, DSNs, revision descriptions and exception text. CLI upgrades MUST use configured text or JSON output. Completion MUST NOT claim transaction commit. Failures MUST propagate and prevent later revisions. No-op upgrades MUST omit execution events.

#### Scenario: Pending revisions execute

- **WHEN** an online upgrade executes pending revisions
- **THEN** each revision has an ordered start and execution-complete event with nonnegative elapsed seconds
- **AND** the start event is available before the revision runs

#### Scenario: A revision fails

- **WHEN** revision execution raises an exception
- **THEN** a failure event identifies the revision and elapsed seconds without the exception text
- **AND** the original failure propagates and no later revision starts

#### Scenario: Database is current

- **WHEN** an upgrade has no pending revisions
- **THEN** no revision start or completion events are emitted
