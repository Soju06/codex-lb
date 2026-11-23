## Why

Operators should be able to distinguish priority and reserve accounts from the dashboard account list without opening the Accounts page.

## What Changes

- Reuse the Accounts page policy badge in the dashboard Plan cell, replacing its visible policy text with the plan name.
- Keep plain plan text for normal or missing policies. Leave account routing, plan sorting, and other views unchanged.

## Impact

- Affected spec: `frontend-architecture`.
- Affected code: dashboard account list and shared account policy badge. No API or setting changes.
