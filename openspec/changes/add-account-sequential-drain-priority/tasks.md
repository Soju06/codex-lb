## 1. Schema

- [x] 1.1 `Account.sequential_drain_priority` nullable Integer column in `app/db/models.py`.
- [x] 1.2 Alembic revision `20261127_052000_add_accounts_sequential_drain_priority` on the current single head (`20260918_000000_merge_scim_and_overflow_heads`), guarded idempotent add-column, downgrade drops the column.

## 2. Balancer

- [x] 2.1 `AccountState.sequential_drain_priority: int | None = None` in `app/core/balancer/logic.py`.
- [x] 2.2 `_sequential_drain_sort_key` becomes `(priority or +inf, effective secondary capacity, stable tie-breaker, account_id)`; unset keeps the current capacity ordering exactly.
- [x] 2.3 Populate the field in both state builders (`_state_from_account`, `_state_for`) in `app/modules/proxy/load_balancer.py`.

## 3. Accounts API

- [x] 3.1 `AccountSummary.sequential_drain_priority` + mapper passthrough (JSON: `sequentialDrainPriority`).
- [x] 3.2 `PUT /api/accounts/{account_id}/sequential-drain-priority` (integer or null; ACCOUNTS_WRITE permission; 404 on missing/marked-for-deletion; selection-cache invalidation), service + repository update methods.

## 4. Dashboard

- [x] 4.1 Frontend schema/api/hook/UI editor next to the routing-policy select (empty = unset, blur/Enter commits, non-integer refused) + zh-CN/en/ko i18n.

## 5. Verification

- [x] 5.1 Balancer unit tests: explicit priority beats capacity; ascending order; unset falls back to capacity ordering; tie-break hash unchanged; other strategies unaffected.
- [x] 5.2 API tests: set, clear, invalid value (fractional/bool), not-found.
- [x] 5.3 Frontend component tests (187 frontend tests green; typecheck + eslint clean).
- [x] 5.4 `scripts/check_migration_topology.py` clean (single head); focused backend pytest green. Note: `openspec` CLI is not installed on this machine, so validation was format-mirrored against existing change folders rather than tool-run; `tests/unit/test_db_migrate.py` has 43 pre-existing failures on this Windows machine (reproduced on pristine HEAD — full-chain upgrade dies at `20260427_130000_add_warmup_model_and_request_kind` batch alter), unrelated to this change; the live upgrade path (single revision from `20260918_000000_merge_scim_and_overflow_heads`) was verified separately.
