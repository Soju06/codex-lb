## ADDED Requirements

### Requirement: HTTP bridge overflow preserves key-scoped quarantine

A quarantine admission failure MUST NOT classify any unrelated key as poisoned.
If an overflow record exists, its deadline MUST be fixed at insertion and MUST
NOT be extended by subsequent arms. A capacity refusal MUST be distinguishable
from a proven dead anchor.

#### Scenario: A poison arm reaches the admission limit

- **WHEN** a poison arm cannot be admitted to the ordinary registry and the reserve has space
- **THEN** a retained overflow record applies only to the rejected key
- **AND** classification of unrelated keys remains unchanged

#### Scenario: Retained overflow expires

- **WHEN** the fixed deadline elapses
- **THEN** repeated arms before that deadline have left it fixed
- **AND** the record does not continue to fence that key


#### Scenario: The reserve is full

- **WHEN** neither a primary slot nor a reserve slot is available
- **THEN** the arm reports the capacity refusal, logs the hashed key and reason without exposing the raw key, and retains no new quarantine entry
- **AND** routing honors existing same-key retry-circuit poison evidence, if present
- **AND** when no local circuit or durable record exists for that key, requests continue under existing evidence rules rather than returning a retryable refusal

#### Scenario: A durable load sees a newly available slot

- **WHEN** a subsequent durable read confirms poison for a key without a retained quarantine entry
- **THEN** it attempts to install a real fence for that key
- **AND** an unrelated key's reserve entry does not affect that decision
