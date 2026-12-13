## ADDED Requirements

### Requirement: Usage refresh recognizes Business Pro Lite as a paid plan

The system MUST recognize and store `self_serve_business_prolite` as its own
paid plan. This plan MUST have no implicit model entitlement via personal
`prolite` or `pro`, and recognition MUST assign no quota capacity.

#### Scenario: A workspace-less Business Pro Lite refresh succeeds

- **GIVEN** a workspace-less account was stored with plan `team`
- **WHEN** its own usage payload reports `self_serve_business_prolite`
- **THEN** the system records the usage and stores `self_serve_business_prolite`
