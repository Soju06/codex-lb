## ADDED Requirements

### Requirement: Accounts page supports filtering by plan

The Accounts page SHALL provide a plan filter populated from the account pool. The plan filter SHALL combine with the existing search and status filters.

#### Scenario: Filter accounts by plan and status

- **WHEN** an operator selects Plus and Active
- **THEN** the list shows active Plus accounts that match the current search

### Requirement: Accounts page remembers the selected sort

The Accounts page SHALL remember the selected sort in the current browser. When the saved sort is unavailable or unsupported, the page SHALL use the default sort.

#### Scenario: Restore a selected sort

- **WHEN** an operator changes the sort and reloads the Accounts page
- **THEN** the previously selected sort is applied
