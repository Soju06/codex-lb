## ADDED Requirements

### Requirement: Optional subscription metadata belongs to a local account
The system SHALL persist an optional date-only subscription end date and optional absolute HTTP/HTTPS seller cabinet URL for each local account. Authorized account writers SHALL be able to save or clear either field independently through one Subscription editor. These fields MUST NOT affect routing, quota, authentication, warmup or account status. Token refresh and same-account reimport MUST preserve them.

#### Scenario: Save and clear independent fields
- **WHEN** an authorized writer saves an end date and seller cabinet URL
- **THEN** subsequent account reads return the saved values for that account only
- **AND** clearing one field preserves the other

#### Scenario: Read-only access
- **WHEN** a read-only operator views an account
- **THEN** the operator can read its subscription information and open its seller link
- **AND** cannot modify the metadata through either UI or API
- **AND** existing identity masking of other fields remains unchanged

#### Scenario: Consolidate duplicates or create a separate import
- **WHEN** existing identity rules consolidate duplicate local accounts
- **THEN** the canonical account retains its own manual metadata
- **AND** metadata from deleted duplicates is not merged
- **AND** a separate import creating a new local account starts with empty manual metadata

#### Scenario: Reject invalid link
- **WHEN** a writer submits a non-absolute URL or a scheme other than HTTP/HTTPS
- **THEN** the request is rejected without modifying either field

#### Scenario: Reimport preserves manual information
- **WHEN** credentials are refreshed or reimported for the same existing account
- **THEN** the saved subscription metadata remains unchanged

### Requirement: Subscription term uses calendar dates
Accounts SHALL show the subscription end date in fixed DD.MM.YYYY format, independent of language or general date preferences, and the difference in calendar days from today in the browser time zone. The stored end date MUST NOT shift with the time zone. The end date SHALL be inclusive. The display SHALL update when the day changes or the page becomes visible again.

#### Scenario: Future date
- **GIVEN** today is 2026-11-26 in the browser time zone
- **WHEN** the end date is 2026-12-15
- **THEN** the display shows 15.12.2026 and 19 remaining days

#### Scenario: Last day and expiration
- **WHEN** today equals the end date
- **THEN** the display identifies today as the last day
- **AND** on later dates it identifies the subscription as expired and shows the end date

### Requirement: Seller shortcut is immediately beside the subscription term
The Accounts list and selected-account panel SHALL show a visible external-link icon immediately beside the subscription term when a seller URL is set. Opening it SHALL use the corresponding account's URL in a new tab with noopener/noreferrer and MUST NOT select another account. Existing warmup information MUST remain available, including on narrow screens.

#### Scenario: Optional metadata
- **WHEN** the seller URL is absent
- **THEN** the icon is hidden
- **AND** with only a URL the shortcut remains available without a date
- **AND** with neither field the metadata area is absent

#### Scenario: Open the account's seller cabinet
- **WHEN** the operator activates the icon beside an account's subscription term
- **THEN** its saved seller URL opens in a separate tab
- **AND** the currently selected account remains unchanged

#### Scenario: Cancel or failed save
- **WHEN** the operator cancels the editor
- **THEN** persisted values remain unchanged
- **AND** if a save fails instead, the editor stays open with its entered values and an error message

### Requirement: Highlight subscriptions with at most five days remaining
The complete subscription term label SHALL be bold red in both the account list and selected-account panel when the remaining calendar days are between zero and five inclusive. Labels with six or more remaining days SHALL retain their normal presentation.

#### Scenario: Inclusive urgency threshold
- **GIVEN** today is 26.11.2026
- **WHEN** a subscription expires on 30.11.2026 or 01.12.2026
- **THEN** its entire date and remaining-days label is bold red
- **AND** a subscription expiring on 02.12.2026 is not emphasized

### Requirement: Compact account list preserves readable metadata
The Accounts list SHALL group subscription date and seller shortcut with the warmup metadata, reduce per-row whitespace, and place the explanatory status note after accounts inside the scroll region. Existing selection, quota windows and keyboard link behavior MUST be preserved. The selected-account detail SHALL retain its larger link control.

#### Scenario: More accounts fit on the same screen
- **GIVEN** a 1440 by 900 CSS-pixel viewport with twelve accounts carrying both quota windows, subscription dates and seller URLs
- **WHEN** the operator views the Accounts list
- **THEN** at least five complete rows fit before the footer without scrolling
- **AND** the date remains DD.MM.YYYY and the seller shortcut stays adjacent to it

### Requirement: Sort by remaining subscription days
The account sort selector SHALL offer ascending and descending subscription-days ordering. Undated accounts SHALL remain last in both directions. Ascending ordering SHALL place expired dates before future dates. Sorting MUST preserve the input array and MUST NOT change account routing or selection.

#### Scenario: Subscription sort directions
- **GIVEN** dated accounts with expiry dates 2026-11-30 and 2026-12-24, and an undated account
- **WHEN** ascending subscription sorting is selected
- **THEN** 2026-11-30 precedes 2026-12-24 and the undated account is last
- **AND** descending sorting reverses the dated accounts while retaining the undated account last
