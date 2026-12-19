## ADDED Requirements

### Requirement: Staggered idle warm-up anchors sliding cycles and excludes long-window cohorts

When an idle short-window primary sample reports a sliding `reset_at` near `observed_at + window_seconds`, staggered idle scheduling MUST anchor the cycle to a deterministic wall-clock grid instead of the sliding deadline, while preserving durable deduplication once the pre-start establishes a fixed window. The staggered idle cohort MUST exclude accounts whose observed usage shows only long windows (`window_minutes > 1440` or secondary/monthly-only snapshots).

#### Scenario: Sliding reset deadline reaches a non-zero stagger slot once
- **GIVEN** staggered idle warm-up is enabled for multiple eligible short-window accounts
- **AND** an account in a non-zero slot repeatedly reports an idle short-window primary sample whose `reset_at` slides forward as `observed_at + window_seconds`
- **WHEN** background usage refresh evaluates that account across 60-second ticks
- **THEN** the account becomes due at its deterministic wall-clock grid slot and sends at most one `primary_idle` warm-up in that cycle
- **AND** once upstream stabilizes `reset_at` for the started rolling window, durable deduplication prevents a duplicate warm-up for that window

#### Scenario: Long-window-only accounts do not occupy short-window stagger slots
- **GIVEN** a mixed pool containing active opted-in short-window accounts and accounts reporting only weekly or monthly windows (`> 1440` minutes or no primary window)
- **WHEN** the staggered idle cohort is constructed from observed usage
- **THEN** only short-window-eligible accounts determine the stagger index and divisor
