## ADDED Requirements

### Requirement: The dashboard supports expanded and compact account views

The Accounts section SHALL offer a compact view and a full-screen view.
When a compact column is selected for sorting, the compact list SHALL sort all
accounts before arranging them into columns.
Existing list headers SHALL continue to alternate between ascending and
descending order.

#### Scenario: Compact sorting crosses column boundaries

- **GIVEN** an Accounts dashboard listing accounts in two compact columns
- **WHEN** the operator sorts by account name
- **THEN** the ordered accounts are partitioned into columns after sorting

#### Scenario: List-only sort is inactive in Compact

- **GIVEN** the standard list is sorted by a column unavailable in Compact
- **WHEN** the operator switches to Compact
- **THEN** Compact shows the source order without an active sort indicator
- **AND** returning to the standard list without choosing a Compact sort restores the previous list sort

#### Scenario: Full-screen scrolling stays within Accounts

- **WHEN** the operator opens Accounts in full-screen view
- **THEN** overflowing account rows can be scrolled inside the Accounts region

#### Scenario: Full-screen Accounts suspends list polling

- **WHEN** an operator opens full-screen Accounts with request logs or conversations selected
- **THEN** the dashboard SHALL suspend queries for both hidden lists and their filters
- **AND** exiting full screen SHALL resume the selected list subject to the operator's permissions
