## ADDED Requirements

### Requirement: HTTP bridge replays a turn rejected for encrypted reasoning

When upstream rejects an HTTP bridge Responses request with `invalid_encrypted_content` before any client-visible output, with no other request pending on the bridge session and no earlier replay, the service MUST attempt one same-account replay without ciphertext-carrying reasoning, compaction, or compaction-summary items, and MUST NOT surface the rejection unless staging or reconnecting fails before sending.

#### Scenario: Rejected turn is replayed without the rejected ciphertext

- **WHEN** upstream returns `invalid_encrypted_content` as an `error` or `response.failed` event for a request carrying reasoning ciphertext, before any client-visible output
- **THEN** the service replays the request once on the same account without the reasoning items, keeping message items, and the client receives the replay's result

#### Scenario: Replay reconnect failure forwards original rejection

- **WHEN** a qualifying replay cannot be staged or fails to reconnect before sending
- **THEN** the service forwards the original `invalid_encrypted_content` error unchanged and does not mask it with a reconnect error

### Requirement: HTTP bridge drops ciphertext upstream already rejected

The service MUST remember, for a bounded time and count, the ciphertext of a request upstream rejected with `invalid_encrypted_content`. Every later HTTP bridge send MUST drop input items carrying remembered ciphertext and MUST leave all other input items, including newer ciphertext, unchanged.

#### Scenario: Later turns drop known-rejected ciphertext before sending

- **WHEN** a later request carries ciphertext that upstream already rejected, alongside newer ciphertext
- **THEN** the service sends it with only the rejected items removed

### Requirement: Unrecoverable encrypted-content rejections are forwarded

The service MUST forward the upstream error unchanged when an `invalid_encrypted_content` rejection carries no ciphertext, follows client-visible output, or rejects the single replay, or when staging or reconnecting the single replay fails before sending, and when upstream returns any other error.

#### Scenario: Rejection without ciphertext or after replay is forwarded

- **WHEN** the rejected request carries no ciphertext, or its single replay is rejected again
- **THEN** the client receives the upstream `invalid_encrypted_content` error and no further replay is attempted
