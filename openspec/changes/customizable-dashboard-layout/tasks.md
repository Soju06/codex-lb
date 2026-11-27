## 1. OpenSpec

- [x] 1.1 Proposal, tasks, and `frontend-architecture` spec delta for the layout control.

## 2. Frontend implementation

- [x] 2.1 New hook `use-dashboard-layout` (section ids, defaults, localStorage persistence, normalization, last-visible guard, move/toggle/restore).
- [x] 2.2 New `dashboard-layout-control` popover (visibility checkboxes, move up/down, restore default) in the dashboard header.
- [x] 2.3 `dashboard-page` renders sections from a registry in the stored order/visibility.
- [x] 2.4 i18n keys `dashboard.layout.*` in en, zh-CN, ko.

## 3. Verification

- [x] 3.1 Hook unit tests: defaults, toggle, last-visible guard, move, restore, persistence across remount, malformed/unknown/missing-id normalization.
- [x] 3.2 Dashboard page tests: default order, stored custom order, live hide/move via the control, restore default, single-section guard.
- [x] 3.3 `vitest` green for the touched suites; `eslint` and `tsc -b` clean.
- [x] 3.4 Frontend build (`vite build`) emitted to `app/static`; served assets verified against the running service.
