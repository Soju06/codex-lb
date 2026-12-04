## ADDED Requirements

### Requirement: Preserve absent retry cooldowns across storage

The HTTP bridge MUST represent the absence of a retry cooldown as zero when translating between process and storage clocks. A missing row or a nonpositive stored deadline MUST NOT create a half-open admission. A positive deadline MUST retain the existing cooldown and expiry behavior.

#### Scenario: Reload a row without a cooldown

- **GIVEN** a durable hard-affinity retry circuit with a zero or negative deadline
- **WHEN** two ordinary requests are admitted across reloads of that row
- **THEN** neither request claims a half-open probe and both may proceed

#### Scenario: Persist a strike without a cooldown

- **WHEN** a strike leaves the process-local cooldown at zero
- **THEN** its durable write carries a zero deadline
- **AND** adopting that returned deadline does not claim a half-open probe
