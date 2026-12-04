## ADDED Requirements

### Requirement: Weekly subscription first

Weekly-first routing SHALL prioritize eligible accounts with the highest reported remaining subscription percentage, rotate equivalent movable requests, and admit purchased balances only after subscription exhaustion across the eligible pool.

#### Scenario: Sticky account at zero

- **WHEN** a movable request has a previous account at zero and another eligible account reports remaining subscription quota
- **THEN** selection routes the request to the account with subscription quota.

#### Scenario: Purchased fallback

- **WHEN** all eligible accounts have confirmed weekly exhaustion
- **THEN** only accounts with available purchased or unlimited credits may be selected.

#### Scenario: Unknown weekly evidence

- **WHEN** an eligible account has unknown weekly usage
- **THEN** that uncertainty prevents fallback to purchased credits.

#### Scenario: Refresh missing weekly evidence before declining

- **WHEN** weekly-first selection finds no usable confirmed subscription, including when confirmed candidates are at their stream cap, and an otherwise scoped routing candidate has missing, expired, or stale weekly evidence
- **THEN** the selector SHALL make one bounded round of coalesced account usage refreshes and rerun the weekly-first decision with committed quota evidence
- **AND** missing or unusable weekly evidence SHALL continue to prevent purchased fallback, including for accounts outside the refresh bound
- **AND** a timed-out refresh round SHALL prevent purchased fallback for the selection
- **AND** this recovery round SHALL preserve account scope, ownership, and retry exclusions

#### Scenario: A later monthly snapshot supersedes an earlier weekly observation

- **GIVEN** the latest monthly-only quota observation comes from a later fetch than the last weekly observation in either storage slot
- **WHEN** weekly-first selection would otherwise admit a purchased balance using the older weekly observation
- **THEN** the weekly quota is unknown and goes through the bounded refresh before selection
- **AND** another monthly-only refresh leaves purchased fallback unavailable

#### Scenario: Retry excludes the funded account

- **WHEN** eligible account A has used 100% of weekly quota and has purchased credits, account B has used 97%, and a retry excludes B
- **THEN** the selector SHALL evaluate subscription exhaustion across the eligible pool before retry exclusions and decline the retry.

#### Scenario: A continuation requires an account owner

- **WHEN** a continuation requires its original account
- **THEN** the proxy SHALL verify that owner's funding eligibility before socket reuse and decline the continuation if the owner cannot serve it.
