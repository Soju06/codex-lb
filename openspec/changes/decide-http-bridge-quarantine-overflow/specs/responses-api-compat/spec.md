## ADDED Requirements

### Requirement: HTTP bridge overflow preserves key-scoped quarantine

A quarantine admission failure MUST NOT classify any unrelated key as poisoned.
If an overflow record exists, its deadline MUST be fixed at insertion and MUST
NOT be extended by subsequent arms. A capacity refusal MUST be distinguishable
from a proven dead anchor.

#### Scenario: A poison arm reaches the admission limit

- **WHEN** a quarantine arm cannot be admitted to the ordinary registry
- **THEN** a retained overflow record applies only to the rejected key
- **AND** classification of unrelated keys remains unchanged

#### Scenario: Retained overflow expires

- **WHEN** the fixed deadline elapses
- **THEN** a later arm did not renew the elapsed record
- **AND** the record does not continue to fence that key
