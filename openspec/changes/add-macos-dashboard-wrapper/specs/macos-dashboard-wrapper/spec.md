## ADDED Requirements

### Requirement: Optional macOS dashboard window

The optional macOS application SHALL connect to the dashboard at `http://127.0.0.1:2455` using the existing dashboard authentication flow. Starting or closing the application SHALL leave the lifecycle of the backend service to the operator.

#### Scenario: Open a running dashboard

- **WHEN** the dashboard is running on the default loopback address and the operator opens the application
- **THEN** the application displays the dashboard in a native window

#### Scenario: Recover from an unavailable backend

- **WHEN** the dashboard cannot be reached
- **THEN** the application offers a retry after the operator starts the backend

### Requirement: Desktop navigation stays on the loopback dashboard

The embedded window SHALL keep its navigation on the configured dashboard origin. When the operator follows an external HTTPS link, the application SHALL open it in the default browser.

#### Scenario: Follow an OAuth link

- **WHEN** the operator follows an external HTTPS authorization link on the dashboard
- **THEN** the default browser opens the link

### Requirement: Dashboard downloads use a save dialog

The application SHALL ask the operator to choose a destination before saving a download from the dashboard.

#### Scenario: Export a file from the dashboard

- **WHEN** the dashboard initiates a supported file download
- **THEN** the application opens a macOS save dialog for the operator

#### Scenario: Download an attachment returned by the dashboard

- **WHEN** a loopback dashboard link returns an HTTP attachment without a download attribute on the link
- **THEN** the application presents the save dialog with the suggested filename
