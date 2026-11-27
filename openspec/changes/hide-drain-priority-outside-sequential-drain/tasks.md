## 1. OpenSpec

- [x] 1.1 Change folder `hide-drain-priority-outside-sequential-drain` (proposal, delta spec on `account-routing`, this task list) created before code.

## 2. Frontend

- [x] 2.1 `account-list.tsx`: optional `drainPriorityApplies` prop (default true); when false the priority header is filtered out, the cell is omitted, the grid drops the 4.5rem track and the container returns to `min-w-[76rem]`.
- [x] 2.2 `dashboard-page.tsx`: derive `drainPriorityApplies` from the settings query (`routingStrategy === "sequential_drain"`, default true while loading) and pass it to `AccountList`.
- [x] 2.3 `account-actions.tsx`: same prop; the priority editor block renders only when it applies. The routing-policy selector is untouched.
- [x] 2.4 `account-detail.tsx` forwards the prop; `accounts-page.tsx` derives it from its existing settings query.

## 3. Tests

- [x] 3.1 `account-list.test.tsx`: with `drainPriorityApplies={false}` no header/cell, grid lacks the 4.5rem track, container is `min-w-[76rem]`.
- [x] 3.2 `account-actions.test.tsx`: with `drainPriorityApplies={false}` no editor, routing-policy selector stays.
- [x] 3.3 dashboard + accounts + i18n + mocks suites green (567 tests); `tsc -b` and eslint clean.

## 4. Verify + deploy

- [x] 4.1 Backend semantics re-confirmed strategy-scoped (`_sequential_drain_sort_key` used only by the `sequential_drain` branch; `_reset_drain_sort_key` excludes the priority) — no backend change needed.
- [x] 4.2 Build (`node node_modules/vite/bin/vite.js build`, 产物直写 `app/static`) with a pre-build backup under `.local-deploy/drain-priority-visibility-20261128/` (static-before + changed-files.sha256).
- [x] 4.3 Deploy: frontend-only change — `app/static` is served per request (no restart needed, per the verified frontend workflow), so acceptance = the new chunks are served (index-CsvO4Jw9.js / dashboard-page-Dvz0KzPG.js both 200, dashboard chunk contains the new branch) + one real `gpt-6-luna` request HTTP 200.
- [x] 4.4 Live confirmation: the live strategy is `sequential_drain`, so the column stays visible; the hiding path is covered by the component tests (a non-drain strategy was not switched in production, which would mutate live routing).
- [x] 4.5 Commit `ba16587e` on `deploy/dispatch-recovery-20261124` (no push).
