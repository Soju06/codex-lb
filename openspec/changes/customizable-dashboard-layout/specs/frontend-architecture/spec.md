## ADDED Requirements

### Requirement: Dashboard section layout customization

The dashboard page SHALL render its sections — overview stats, credits & usage, accounts, and request logs/conversations — in an operator-controlled order with per-section visibility. The page SHALL expose a layout control in its header listing those sections with a visibility toggle and move-up/move-down controls, plus a restore-default action that is available whenever the layout differs from the default. The default layout SHALL be today's fixed order (stats, usage, accounts, requests) with every section visible, so a fresh browser sees no change.

The layout SHALL persist per browser in localStorage and SHALL be reapplied on subsequent loads. Stored layouts SHALL be normalized on load: unknown section ids SHALL be dropped, sections missing from the stored layout SHALL be appended as visible in canonical order, and duplicate ids SHALL collapse to their first occurrence. The page SHALL keep at least one section visible: hiding the last visible section SHALL be refused. Malformed or unreadable stored layouts SHALL fall back to the default layout without breaking the page. The control SHALL NOT change any backend state; the layout is a per-browser presentation preference.

#### Scenario: Default layout matches the fixed section order

- **GIVEN** a browser with no stored dashboard layout
- **WHEN** the operator opens the dashboard
- **THEN** the stats, usage, accounts, and request-log sections render in that order
- **AND** every section is visible

#### Scenario: Operator hides and reorders sections

- **WHEN** the operator opens the layout control
- **AND** hides the credits & usage section and moves the accounts section above the stats section
- **THEN** the page immediately renders accounts, stats, and the request-log section without the usage section

#### Scenario: Layout survives a reload

- **GIVEN** the operator customized the layout
- **WHEN** the dashboard is reloaded in the same browser
- **THEN** the stored visibility and order are reapplied

#### Scenario: Last visible section cannot be hidden

- **GIVEN** only one section is visible
- **WHEN** the operator opens the layout control
- **THEN** the visibility toggle of that last visible section is disabled

#### Scenario: Malformed stored layout falls back to defaults

- **GIVEN** the stored layout is unreadable, references unknown section ids, or hides every section
- **WHEN** the dashboard loads
- **THEN** the page renders the default layout (unknown ids dropped, missing sections appended, one section forced visible) without errors

#### Scenario: Restore default resets a customized layout

- **GIVEN** the operator customized the layout
- **WHEN** the operator activates restore-default
- **THEN** every section is visible again in the default order
