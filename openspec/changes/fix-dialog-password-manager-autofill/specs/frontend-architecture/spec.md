## ADDED Requirements

### Requirement: Open dialogs leave page-level third-party surfaces usable

The shared dashboard dialog MUST keep pointer events enabled on `<body>` so third-party surfaces above the overlay can receive clicks. The overlay MUST block clicks to the page behind it. Outside presses MUST dismiss a dismissible dialog only when they land on the overlay. Dialogs MUST retain focus trapping, assistive-technology isolation, scroll locking, and Escape dismissal.

#### Scenario: Password-manager suggestion over an open dialog

- **GIVEN** an open dashboard dialog
- **AND** an element appended to `<body>` outside the dialog content and drawn above
  the overlay
- **WHEN** the person clicks that element
- **THEN** the element receives the click
- **AND** the dialog stays open

#### Scenario: Overlay still dismisses and blocks the page

- **GIVEN** an open dashboard dialog that allows outside dismissal
- **WHEN** the person presses the overlay
- **THEN** the dialog closes
- **AND** no element of the page behind the overlay receives the press
