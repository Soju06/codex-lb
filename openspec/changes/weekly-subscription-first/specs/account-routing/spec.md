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
