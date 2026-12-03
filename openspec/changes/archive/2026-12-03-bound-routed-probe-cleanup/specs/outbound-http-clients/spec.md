## ADDED Requirements

### Requirement: Native helper command dispatch is bounded

Python MUST bound native helper command dispatch, including waiting for the shared write lock and draining stdin, to two seconds. A dispatch timeout after writing starts MUST retire the affected helper generation. A dispatch timeout MUST NOT make any command eligible for replay. Stream cancellation MUST release the local registration within a bounded interval even when the helper cannot accept or acknowledge cancellation.

#### Scenario: The helper stops reading commands

- **GIVEN** a native helper is stalled while accepting a writable command
- **WHEN** a native stream is cancelled
- **THEN** both the blocked command dispatch and the cancellation wait are bounded
- **AND** Python releases the cancelled stream registration
