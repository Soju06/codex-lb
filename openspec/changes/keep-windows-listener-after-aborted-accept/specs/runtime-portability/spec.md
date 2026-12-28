## ADDED Requirements

### Requirement: Windows listener survives clients that reset before accept

On Windows, the main server listener MUST keep accepting connections after a client resets its connection before the server has accepted it. Classification MUST use the typed `winerror` field. Accept errors that do not mean the connecting client went away MUST keep the runtime's own handling.

#### Scenario: Aborted client does not close the listener

- **WHEN** a client connects and resets its connection before it is accepted on Windows
- **THEN** the listening socket stays open
- **AND** the next client is accepted and served

#### Scenario: Other accept errors are not retried

- **WHEN** an accept fails with an error that does not mean the client went away
- **THEN** the error reaches the event loop unchanged

#### Scenario: Shutdown ends the pending accept

- **WHEN** the server stops while an accept is pending
- **THEN** the pending accept is cancelled
- **AND** no further accept is started
