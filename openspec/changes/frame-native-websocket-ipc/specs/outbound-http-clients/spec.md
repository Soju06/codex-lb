## ADDED Requirements

### Requirement: Opaque native WebSocket messages fit IPC framing

On a connection whose client explicitly opts in with `ipc_fragments`, the native
helper MUST split opaque WebSocket messages into events within the IPC reader
line limit. The client MUST confirm helper support before opting in and MUST
reconstruct one message within the connection's configured receive bound.
Without opt-in, the helper MUST retain protocol-v1 whole-message delivery.

#### Scenario: An opaque message needs more than one IPC line

- **WHEN** opaque text or binary arrives in multiple IPC fragments
- **THEN** the receiver delivers one original message in order
- **AND** send acknowledgements can complete between fragments

#### Scenario: Fragment sequence breaks the contract

- **WHEN** a message exceeds its receive bound or a different message interrupts its fragments
- **THEN** the receiver fails only the affected native request

#### Scenario: Legacy protocol-v1 client connects without opting in

- **GIVEN** the helper advertises fragment support
- **WHEN** the client opens a native WebSocket without requesting fragments
- **THEN** the helper emits one event per original opaque message in the legacy event shape
