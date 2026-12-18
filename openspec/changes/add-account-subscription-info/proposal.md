## Why

Operators who manage multiple accounts need to see when each purchased subscription ends and open its seller page from the dashboard. The Accounts list also needs to fit and order this information across larger pools.

## What Changes

- Add optional per-account subscription expiry and seller URL, editable in one dialog.
- Show the expiry and remaining days in the list and details, with a shortcut to the seller page and an alert style in the last five days.
- Compact account rows and sort by subscription expiry in either direction, leaving undated accounts last.

## Capabilities

### New Capabilities

- `account-subscription-info` covers optional subscription metadata and its Accounts presentation.

### Modified Capabilities

None.

## Impact

Accounts database migration, API and dashboard. Both fields default to empty. Routing, quota, account status and token handling keep their existing behavior.
