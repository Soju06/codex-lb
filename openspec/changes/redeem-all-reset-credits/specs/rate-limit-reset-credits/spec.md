## ADDED Requirements

### Requirement: Operators can review every eligible account's credit before a bulk redeem

The Accounts page SHALL offer a **Redeem all resets** action to principals with account write access, hidden when no account is eligible. An account is eligible when its summary reports an available reset credit and its status is not `paused`, `reauth_required` or `deactivated`. The action SHALL open a confirmation listing each eligible account and its credit count, and SHALL NOT redeem anything until confirmed.

#### Scenario: Eligible accounts are listed before redeeming
- **GIVEN** three accounts where two are active with banked credits and one is paused with a banked credit
- **WHEN** the operator opens **Redeem all resets**
- **THEN** the dialog lists the two active accounts with their credit counts
- **AND** no consume request has been sent

#### Scenario: The action is not offered without a redeemable credit or write access
- **WHEN** no account is eligible, or the session is read-only
- **THEN** the **Redeem all resets** action is not shown

### Requirement: Bulk redeem reuses the per-account redemption path

On confirmation the dashboard SHALL redeem each listed account's own
soonest-expiring credit through the per-account consume endpoint. Each account
MUST receive one request, sequentially, with a distinct `redeem_request_id`.
The dashboard MUST NOT pool credits across accounts or use a bulk endpoint.

#### Scenario: Confirming redeems each account once
- **GIVEN** the dialog lists two accounts
- **WHEN** the operator confirms
- **THEN** one consume request is sent per listed account, one after the other, each with its own `redeem_request_id`
- **AND** the dialog closes and a success notice is shown when every account redeemed

### Requirement: Bulk redeem retries an unanswered request with its request id

While the Accounts page stays open, an account whose bulk consume request
ended without a consume result MUST reuse that `redeem_request_id` the next
time it is redeemed in bulk, even after the dialog was closed and reopened.

#### Scenario: An unanswered redeem is retried with its request id
- **GIVEN** a bulk run in which one account's consume request ended without a consume result
- **WHEN** the operator closes the dialog, reopens it and confirms again
- **THEN** that account's consume request carries the same `redeem_request_id` as before
- **AND** the other accounts receive new `redeem_request_id` values

### Requirement: Bulk redeem reports outcomes and refreshes account data

A failure for one account MUST NOT stop processing other accounts. The
dashboard SHALL report each account's outcome, keep the dialog open while any
account failed, and refresh account data afterwards.

#### Scenario: One account failing does not hide the others
- **GIVEN** the dialog lists two accounts and the first consume request is rejected
- **WHEN** the operator confirms
- **THEN** the second account is still attempted
- **AND** the dialog stays open showing the failure reason for the first account and success for the second

#### Scenario: Duplicate confirmation labels remain distinguishable
- **GIVEN** two eligible accounts have the same display label
- **WHEN** the operator opens the confirmation
- **THEN** each matching label has an account identifier beside it
- **AND** email labels retain privacy blurring when enabled

#### Scenario: An already redeemed credit does not count as a new redemption
- **GIVEN** the consume endpoint returns `already_redeemed` for an account
- **WHEN** the bulk action reports the outcome
- **THEN** that account is reported as failed with an explanation
- **AND** the dialog stays open
