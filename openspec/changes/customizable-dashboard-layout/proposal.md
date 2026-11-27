## Why

The dashboard renders a fixed section stack: overview stats, then credits/usage donuts (plus the weekly pace card), then accounts, then the request-log/conversations view. Operators use these surfaces very differently — someone routing traffic lives in the request log and scrolls past stats and donuts on every visit, while someone watching account health wants accounts first. The only customization that exists today is per-table (request-log columns, account view mode, account sort); the page-level section order and visibility are hard-coded, so the layout cannot match how an operator actually works.

## What Changes

- The dashboard page header gains a layout control (popover) listing the four page sections: overview stats, credits & usage, accounts, and request logs/conversations.
- Each section can be hidden or shown and moved up/down; the resulting visibility and order persist per browser in localStorage under `codex-lb-dashboard-section-layout:v1`.
- Defaults reproduce today's fixed order with every section visible (zero-config); a restore-default action resets the layout.
- A stored layout is normalized on load: unknown section ids are dropped, sections added by later releases are appended as visible, and at least one section always stays visible so the page can never render empty. Malformed or unreadable storage falls back to the default layout without breaking the page.
- No backend, API, schema, settings, or dependency changes.

## Capabilities

### Modified Capabilities

- `frontend-architecture`: new requirement `Dashboard section layout customization` covering the control, the persisted layout, normalization rules, and the at-least-one-visible invariant.

## Impact

- `frontend/src/features/dashboard/hooks/use-dashboard-layout.ts` (new), `frontend/src/features/dashboard/components/dashboard-layout-control.tsx` (new), `frontend/src/features/dashboard/components/dashboard-page.tsx` (section registry + header control), `frontend/src/i18n/locales/{en,zh-CN,ko}.json`, frontend tests. No Python changes, no new dependencies, no migrations.
