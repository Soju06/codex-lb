## ADDED Requirements

### Requirement: The dashboard supports expanded and compact account views

The Accounts section SHALL offer a compact view and a full-screen view.
The compact list SHALL sort the entire list before arranging it into columns.
Existing list headers SHALL continue to alternate between ascending and
descending order.

#### Scenario: Compact sorting crosses column boundaries

- **GIVEN** an Accounts dashboard listing accounts in two compact columns
- **WHEN** the operator sorts by account name
- **THEN** the ordered accounts are partitioned into columns after sorting

#### Scenario: Full-screen scrolling stays within Accounts

- **WHEN** the operator opens Accounts in full-screen view
- **THEN** overflowing account rows can be scrolled inside the Accounts region
