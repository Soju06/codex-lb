## Why

The per-account sequential drain priority only orders candidates inside the
`sequential_drain` strategy (`_sequential_drain_sort_key`, used solely by that
branch; `_reset_drain_sort_key` and every weighted/round-robin path ignore the
field). The dashboard nevertheless always rendered the priority column and the
account-detail editor, so under any other strategy the UI offered a value that
routing silently ignored — the operator sees a number with no effect and cannot
tell whether it is wired up.

## What Changes

- The dashboard account list omits the priority column (header, cells, grid
  track and the wider minimum width) unless the configured routing strategy is
  `sequential_drain`.
- The account-detail priority editor is omitted on the same condition; the
  routing-policy selector stays, because that policy does apply outside drain.
- Both surfaces keep showing the control while the settings query is in flight
  (default-applies), so a reload does not flash the column away.

## Impact

- Frontend only: `features/dashboard/components/account-list.tsx` (new optional
  `drainPriorityApplies` prop, default true), `dashboard-page.tsx` and
  `features/accounts/components/accounts-page.tsx` derive it from the settings
  query, `account-detail.tsx` forwards it, `account-actions.tsx` gates the
  editor.
- No backend, schema, or API change: the backend semantics are unchanged and
  already strategy-scoped. No settings, no migration.
- Out of scope: changing the priority's effect, or hiding the persisted values
  (they remain stored and re-appear when the operator switches back to
  `sequential_drain`).
