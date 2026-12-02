## ADDED Requirements

### Requirement: Opaque native WebSocket messages fit IPC framing

The native helper MUST split opaque WebSocket messages into events within the IPC
reader line limit. The receiver MUST negotiate framing support before dispatch
and reconstruct one message within the connection's configured receive bound.

#### Scenario: An opaque message needs more than one IPC line

- **WHEN** opaque text or binary arrives in multiple IPC fragments
- **THEN** the receiver delivers one original message in order
- **AND** send acknowledgements can complete between fragments

#### Scenario: Fragment sequence breaks the contract

- **WHEN** a message exceeds its receive bound or a different message interrupts its fragments
- **THEN** the receiver fails only the affected native request
