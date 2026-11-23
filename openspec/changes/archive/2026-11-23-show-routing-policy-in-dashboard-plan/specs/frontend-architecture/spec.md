## ADDED Requirements

### Requirement: Dashboard account plan cells indicate manual routing policy

The dashboard account list SHALL show the account plan name in the existing Plan column. For `burn_first` and `preserve` accounts, the cell SHALL reuse the Accounts page policy badge styling and icon (amber flame and blue shield respectively), with the plan name as its visible text and the policy name available as a tooltip. For `normal` or omitted policies, the cell SHALL retain plain plan text. The Plan column SHALL continue sorting by plan name independently of routing policy.

#### Scenario: Non-normal policies use the plan name in the badge

- **WHEN** the dashboard account list renders `burn_first` and `preserve` accounts
- **THEN** the existing Plan cells show the plan names in the matching flame and shield badges
- **AND** hovering over each badge reveals its routing policy name

#### Scenario: Normal and missing policies keep the existing plan display

- **WHEN** the dashboard account list renders an account with `normal` or no routing policy
- **THEN** its Plan cell shows the plain plan name without a policy badge

#### Scenario: Sorting remains independent of policy

- **WHEN** an operator sorts the dashboard account list by Plan
- **THEN** the rows are sorted by plan name without considering routing policy
