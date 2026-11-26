## Why

`sequential_drain` picks the usable account with the lowest effective secondary capacity, then breaks ties by a salted hash of the account id. Operators have no way to say "drain this account first" — the only lever is the account's plan tier (which sets the capacity fallback) or waiting for a weekly reset. Maintenance windows and account rotations need an explicit, operator-set order.

## What Changes

- `accounts` gains a nullable integer column `sequential_drain_priority` (NULL = unset). No backfill: existing rows keep today's behaviour.
- `sequential_drain` ordering becomes `(explicit priority or +inf, effective secondary capacity, stable tie-breaker hash, account_id)`: accounts with an explicit priority are drained first in ascending numeric order (1 first); accounts without a priority keep the exact current capacity → hash → id ordering.
- New write endpoint `PUT /api/accounts/{account_id}/sequential-drain-priority` accepting an integer or `null` (clear), mirroring the routing-policy endpoint's permission, not-found, and cache-invalidation behaviour. `GET /api/accounts` summaries expose the field.
- Dashboard account actions gain a numeric editor next to the routing-policy select (empty = unset; blur/Enter commits; non-integer input is refused).
- Alembic revision `20261127_051500_add_accounts_sequential_drain_priority` (guarded add-column on the current single head, downgrade drops the column).

## Capabilities

### Modified Capabilities

- `account-routing`: the `Sequential drain routing` requirement gains the priority-first ordering; a new `Account sequential drain priority` requirement covers persistence, the API, and the dashboard editor.

## Impact

- `app/db/models.py`, one Alembic revision, `app/core/balancer/logic.py` (`AccountState`, `_sequential_drain_sort_key`), `app/modules/proxy/load_balancer.py` (both state builders), `app/modules/accounts/{api,service,repository,schemas,mappers}.py`, `frontend/src/features/accounts/**`, `frontend/src/i18n/locales/{zh-CN,en,ko}.json`.
- Default behaviour is unchanged when no priority is set (zero-config); no new env var or setting. Tests cover the ordering contract (priority beats capacity, ascending order, unset falls back to capacity, tie-break unchanged), the endpoint (set/clear/not-found/invalid), and the dashboard editor.
