# telemetry Delta

## MODIFIED Requirements

### Requirement: One-time consent dialog with exact payload preview

The dashboard MUST present a one-time consent dialog on first entry while consent is
`undecided`, and the dialog MUST make available the exact snapshot envelope the instance would
transmit at that moment. Preview and sender MUST use one shared envelope constructor. The
preview timestamp MUST record preview generation time as a representative current timestamp;
the actual send MUST regenerate that value at transmission time.

#### Scenario: Undecided operator sees payload preview

- **WHEN** an operator opens the dashboard while consent is `undecided`
- **THEN** a dialog shows a single short paragraph describing what is and is not collected,
  with equally prominent enable and disable actions
- **AND** the raw envelope is not rendered until the operator opens the disclosure control
- **AND** opening that control reveals the live snapshot JSON without leaving the dialog

#### Scenario: Decision is final until changed in settings

- **WHEN** the operator chooses disable in the dialog
- **THEN** consent persists as `disabled`, no snapshot is transmitted afterward, and the
  dialog never reappears

#### Scenario: Decided consent status is a cheap read

- **WHEN** the dashboard reads consent after a persisted decision without requesting a preview
- **THEN** the response contains `preview: null` and no snapshot aggregation query runs

#### Scenario: Settings explicitly requests collected data

- **WHEN** the settings view requests a preview for any consent state
- **THEN** the response contains a current snapshot envelope built with the same schema as the sender

## ADDED Requirements

### Requirement: Consent controls and opt-out disclosure

The dialog MUST disclose before either decision that disabling sends one opt-out notice containing the installation identifier. Both actions MUST be equally prominent and accessible without opening or scrolling past the preview. The dashboard MUST persist a decision and stop prompting after it.

#### Scenario: Opt-out notice is visible before either decision

- **WHEN** the consent dialog opens
- **THEN** the opt-out disclosure is visible before selecting either action

### Requirement: Dismissal is scoped to an installation

Dismissing without a decision MUST leave consent undecided. The browser MUST remember dismissal for the current installation and MUST prompt for a different undecided installation. The settings view MUST still offer the decision controls and preview.

#### Scenario: Dismissal is remembered and changes nothing else

- **WHEN** the operator dismisses the dialog with Escape, the backdrop, or the close control
- **THEN** no consent decision is persisted and the reported consent state stays `undecided`
- **AND** re-entering the same installation in the same browser does not present the dialog again
- **AND** visiting a different undecided installation in the same browser presents its dialog
- **AND** the settings view still offers the toggle and the collected-data preview

### Requirement: Consent preview API limits snapshot aggregation

The consent API MUST build a preview only while the undecided dialog is eligible or when the settings view requests it. The response MUST retain its preview field and set it to null when neither condition holds.

#### Scenario: No preview for decided consent

- **WHEN** the dashboard reads a persisted decision without asking for a preview
- **THEN** the response uses `preview: null`
