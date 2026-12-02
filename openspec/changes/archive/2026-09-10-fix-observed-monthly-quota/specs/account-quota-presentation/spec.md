## ADDED Requirements

### Requirement: Observed monthly quota is independent of plan capacity

Poll and live ingestion MUST classify a lone 40320–46080 minute primary quota as monthly. Account summaries MUST show the observed duration and remaining percentage and leave unknown capacity null. Routing, recovery and presentation MUST use current observed monthly evidence independent of credit capacity.

#### Scenario: Team monthly observation
- **WHEN** a Team account reports a lone primary quota of 43200 or 43800 minutes with 96 percent used
- **THEN** its summary exposes 4 percent monthly remaining and the observed duration
- **AND** it exposes no synthetic primary or secondary quota and no invented monthly credits

#### Scenario: Zero-duration secondary placeholder
- **WHEN** a monthly primary observation includes a secondary window with zero duration
- **THEN** it is normalized to monthly only

#### Scenario: Paid plan upgrade
- **WHEN** a paid account has a valid non-monthly sample more than the same-fetch margin after its monthly sample
- **THEN** account presentation, routing and recovery use the newer quota and omit the stale monthly quota

#### Scenario: Exhausted current monthly observation
- **WHEN** a paid account's current monthly observation remains exhausted
- **THEN** background recovery does not mark the account active based only on a primary sample

#### Scenario: Older primary slot replaced by monthly
- **WHEN** a monthly-only observation supersedes a primary row outside the same-fetch margin
- **THEN** the older primary row no longer contributes to routing pressure

#### Scenario: Ordinary and out-of-band windows
- **WHEN** primary duration is 300, 10080, 40319 or 46081 minutes, or a positive-duration secondary exists
- **THEN** monthly-only normalization does not replace those windows

## RENAMED Requirements

- FROM: `### Requirement: Free-account quota surfaces are monthly-only`
- TO: `### Requirement: Monthly-only account quota surfaces`
